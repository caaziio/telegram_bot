"""Supabase <-> SQLite synchronisation and workflow persistence."""

import asyncio
import json
import os
import sqlite3
import threading
import time

from bot.config import debug_log
from bot.db.connection import db_lock, get_db, supabase_client, workflow_sync_lock
from bot.services.token_indicators import (
    hydrate_wallet_payments_indicators,
    synthesize_token_indicators,
)

_sync_run_lock = threading.Lock()


def sync_from_supabase():
    """Pull data from Supabase REST API into local SQLite cache"""
    if not supabase_client:
        return
    # On a slow connection one sync can outlast the 60 s loop interval; never run two.
    if not _sync_run_lock.acquire(blocking=False):
        return
    try:
        _sync_from_supabase()
    finally:
        _sync_run_lock.release()


def _sync_from_supabase():
    try:
        with db_lock:
            conn = get_db()
            cursor = conn.cursor()

            # Sync Settings
            try:
                res = supabase_client.table('settings').select('*').execute()
                if res.data:
                    for row in res.data:
                        k = row.get('key')
                        v = row.get('value')
                        if k is not None and v is not None:
                            cursor.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (k, v))
            except Exception as e:
                print(f"[SUPABASE] Settings pull notice: {e}", flush=True)

            # Sync Workflows & Rules. Serialize this with cloud-first writes so a
            # periodic pull can never overwrite an in-flight workflow save.
            try:
                with workflow_sync_lock:
                    wf_res = supabase_client.table('workflows').select('*').execute()
                    rules_res = supabase_client.table('rules').select('*').execute()
                    if wf_res.data:
                        rules_by_wf = {}
                        if rules_res.data:
                            for r in rules_res.data:
                                w_id = r.get('workflow_id')
                                if w_id is not None:
                                    rules_by_wf.setdefault(w_id, []).append(r)

                        for wf in wf_res.data:
                            wf_id = wf.get('id')
                            is_active_val = 1 if wf.get('is_active') is not False else 0
                            cursor.execute("""
                                INSERT INTO workflows (id, name, source_channel, source_channel_id, target_channel, target_channel_id, is_active)
                                VALUES (?, ?, ?, ?, ?, ?, ?)
                                ON CONFLICT(id) DO UPDATE SET
                                    name=excluded.name,
                                    source_channel=excluded.source_channel,
                                    source_channel_id=excluded.source_channel_id,
                                    target_channel=excluded.target_channel,
                                    target_channel_id=excluded.target_channel_id,
                                    is_active=excluded.is_active
                            """, (
                                wf_id,
                                wf.get('name'),
                                wf.get('source_channel'),
                                wf.get('source_channel_id'),
                                wf.get('target_channel'),
                                wf.get('target_channel_id'),
                                is_active_val
                            ))

                            cursor.execute("DELETE FROM rules WHERE workflow_id = ?", (wf_id,))
                            for r in rules_by_wf.get(wf_id, []):
                                cursor.execute("""
                                    INSERT INTO rules (workflow_id, rule_type, search_text, replace_text, time_min, time_max)
                                    VALUES (?, ?, ?, ?, ?, ?)
                                """, (
                                    wf_id,
                                    r.get('rule_type'),
                                    r.get('search_text'),
                                    r.get('replace_text'),
                                    r.get('time_min'),
                                    r.get('time_max')
                                ))
            except Exception as e:
                print(f"[SUPABASE] Workflows/Rules pull notice: {e}", flush=True)

            conn.commit()

        # Sync DEX Validated (instant) then Wallet Payments directly from Supabase
        sync_dex_validated_from_supabase()
        sync_wallet_payments_from_supabase()
    except Exception as e:
        print(f"[SUPABASE] Sync error: {e}", flush=True)

# How far behind the newest cloud id unfinished rows are re-read, so cloud-side
# updates (enrichment, 1h/4h metrics) still reach the local cache.
SYNC_OVERLAP_ROWS = 300
# Small pages: a page must download inside the HTTP timeout even on a slow link.
SYNC_PAGE_SIZE = 200  # upper bound; pages start at 50 and adapt
# Older rows are back-filled newest first for at most this long per sync run.
BACKFILL_SECONDS_PER_RUN = 40
_backfill_cursor = {}  # table -> lowest cloud id fetched so far; 0 once complete


# Page size adapts to the connection: halved after a failed or slow page, grown
# back after fast ones. Rows are ~4 KB (message + metrics JSON) and the server
# does not gzip, so on a slow link 100 rows can outlast the HTTP timeout.
_page_size = {'value': 50}
MIN_PAGE_SIZE = 10


def _fetch_page(table, select, newer_than=None, older_than=None, retries=3, unfinished_only=False):
    """One page of rows: ascending from ``newer_than`` or descending below ``older_than``.

    Callers must treat a page shorter than ``_page_size['value']`` at call time as the
    last one, so they read the size used from the second return value.
    """
    last_err = None
    for attempt in range(retries):
        size = _page_size['value']
        started = time.time()
        try:
            q = supabase_client.table(table).select(select)
            if older_than is not None:
                q = q.lt('id', older_than).order('id', desc=True)
            else:
                q = q.gte('id', newer_than or 0).order('id', desc=False)
            if unfinished_only:
                q = q.or_('perf_checked_stage.is.null,perf_checked_stage.lt.3')
            data = q.limit(size).execute().data or []
            elapsed = time.time() - started
            if elapsed > 30 and size > MIN_PAGE_SIZE:
                _page_size['value'] = max(MIN_PAGE_SIZE, size // 2)
            elif elapsed < 5 and size < SYNC_PAGE_SIZE:
                _page_size['value'] = min(SYNC_PAGE_SIZE, size * 2)
            return data, size
        except Exception as e:
            last_err = e
            if size > MIN_PAGE_SIZE:
                _page_size['value'] = max(MIN_PAGE_SIZE, size // 2)
                print(f"[SUPABASE] {table} page of {size} rows failed ({e}); retrying with {_page_size['value']}.", flush=True)
            time.sleep(2 * (attempt + 1))
    raise last_err


def _min_cloud_id(table):
    with db_lock:
        row = get_db().execute(f"SELECT MIN(cloud_id) FROM {table}").fetchone()
    return int(row[0]) if row and row[0] is not None else None


# Rows change after insert only while enrichment and the 1h/4h results are filled in
# (perf_checked_stage < 3). Those are re-read every few minutes; new rows every run.
OVERLAP_REFRESH_SECONDS = 300
_last_overlap_refresh = {}


def _sync_forward(table, select, merge_rows, start_id, newest_local_id=None):
    """New rows (id > newest_local_id) every run, plus a periodic re-read of
    unfinished rows from ``start_id`` onward so cloud-side updates reach the cache."""
    def pull(cursor_id, unfinished_only):
        total = 0
        while True:
            data, size = _fetch_page(table, select, newer_than=cursor_id, unfinished_only=unfinished_only)
            if not data:
                break
            total += merge_rows(data)
            batch_max_id = max((item.get('id') or 0) for item in data)
            if len(data) < size or batch_max_id < cursor_id:
                break
            cursor_id = batch_max_id + 1
        return total

    if newest_local_id is None:
        return pull(start_id, False)
    total = pull(newest_local_id + 1, False)
    now = time.time()
    if now - _last_overlap_refresh.get(table, 0) >= OVERLAP_REFRESH_SECONDS:
        total += pull(start_id, True)
        _last_overlap_refresh[table] = now
    return total


def _backfill(table, select, merge_rows):
    """Download older rows, newest first, for up to BACKFILL_SECONDS_PER_RUN.

    An empty cache starts from the newest row, so the dashboard shows recent data
    within a page or two; each later run continues further back until done.
    """
    cursor = _backfill_cursor.get(table)
    if cursor == 0:
        return 0
    if cursor is None:
        cursor = _min_cloud_id(table)  # None for an empty cache: start at the top
    total = 0
    deadline = time.time() + BACKFILL_SECONDS_PER_RUN
    while time.time() < deadline:
        data, size = _fetch_page(table, select, older_than=cursor if cursor is not None else 2 ** 62)
        ids = [item['id'] for item in data if item.get('id') is not None]
        if not ids:
            _backfill_cursor[table] = 0
            print(f"[SUPABASE] {table}: local cache has all older rows.", flush=True)
            break
        total += merge_rows(data)
        cursor = min(ids)
        _backfill_cursor[table] = cursor
        if len(data) < size:
            _backfill_cursor[table] = 0
            print(f"[SUPABASE] {table}: local cache has all older rows.", flush=True)
            break
    if total:
        print(f"[SUPABASE] {table}: loaded {total} older rows (back to cloud id {cursor}).", flush=True)
    return total


def _to_sqlite_value(value):
    if isinstance(value, (dict, list)):
        return json.dumps(value)
    if hasattr(value, 'isoformat'):
        return str(value)
    return value


def _max_cloud_id(table):
    with db_lock:
        row = get_db().execute(f"SELECT COALESCE(MAX(cloud_id), 0) FROM {table}").fetchone()
    return int(row[0] or 0)


def _merge_cloud_rows(table, rows, cols, update_exprs, find_local_id):
    """Merge Supabase rows (dicts that carry ``cloud_id``) into the local cache.

    Rows are matched by ``cloud_id`` first and then by the table's natural key, so
    a row the bot saved locally before it reached Supabase is updated in place.
    The Supabase id is never written into the local ``id`` column, which is what
    used to collide with locally assigned ids and fail the whole sync every minute.
    A row that still fails is skipped on its own instead of dropping its batch.
    """
    if not rows:
        return 0
    insert_cols = cols + ['cloud_id']
    insert_sql = (
        f"INSERT INTO {table} ({', '.join(insert_cols)}) "
        f"VALUES ({', '.join(':' + c for c in insert_cols)})"
    )
    set_parts = [f"{c}={update_exprs.get(c, ':' + c)}" for c in cols] + ["cloud_id=:cloud_id"]
    update_sql = f"UPDATE {table} SET {', '.join(set_parts)} WHERE id=:_local_id"

    merged = failed = 0
    first_error = None
    with db_lock:
        conn = get_db()
        cur = conn.cursor()
        for row in rows:
            try:
                local_id = find_local_id(cur, row)
                if local_id is None:
                    cur.execute(insert_sql, row)
                else:
                    cur.execute(update_sql, {**row, '_local_id': local_id})
                merged += 1
            except sqlite3.Error as e:
                failed += 1
                first_error = first_error or e
        conn.commit()
    if failed:
        print(f"[SUPABASE] {table} sync: skipped {failed} of {len(rows)} rows ({first_error})", flush=True)
    return merged


WALLET_PAYMENT_COLS = [
    "tracked_address", "sender_address", "amount", "mint", "signature", "timestamp",
    "token_name", "ca", "platform", "market_cap", "age", "perf_5m", "perf_1h", "perf_6h", "perf_24h",
    "liquidity_usd", "volume_5m", "volume_1h", "volume_6h", "volume_24h",
    "dex_url", "migration_status", "status", "reason", "formatted_message", "created_at", "migration_age",
    "max_mc_1h", "peak_mult_1h", "min_mc_1h", "min_dd_1h_pct", "pre_peak_low_mc_1h", "pre_peak_dd_1h_pct", "path_1h",
    "max_mc_4h", "peak_mult_4h", "min_mc_4h", "min_dd_4h_pct", "pre_peak_low_mc_4h", "pre_peak_dd_4h_pct", "path_4h",
    "perf_checked_stage", "metrics_data",
]
_WALLET_PERF_COLS = {
    "max_mc_1h", "peak_mult_1h", "min_mc_1h", "min_dd_1h_pct", "pre_peak_low_mc_1h", "pre_peak_dd_1h_pct", "path_1h",
    "max_mc_4h", "peak_mult_4h", "min_mc_4h", "min_dd_4h_pct", "pre_peak_low_mc_4h", "pre_peak_dd_4h_pct", "path_4h",
    "perf_checked_stage", "metrics_data",
}
# Never let an empty cloud value wipe metrics the bot already computed locally.
_WALLET_UPDATE_EXPRS = {c: f"COALESCE(:{c}, {c})" for c in _WALLET_PERF_COLS}
_UNENRICHED_TOKEN_NAMES = ('', 'SOL', 'USDT', 'USDC', 'WSOL', 'WRAPPED SOL', 'UNKNOWN')


def _prepare_wallet_payment(item):
    """Normalise one Supabase wallet_payments row, or return None to skip it.

    The local cache intentionally holds only fully enriched payments."""
    token_name = str(item.get('token_name') or '').strip()
    market_cap = str(item.get('market_cap') or '').strip()
    age = str(item.get('age') or '').strip()
    if (
        token_name.upper() in _UNENRICHED_TOKEN_NAMES
        or not str(item.get('ca') or '').strip()
        or market_cap.upper() in ('', 'UNKNOWN')
        or age.upper() in ('', 'UNKNOWN')
        or not str(item.get('dex_url') or '').strip()
    ):
        return None

    row = {c: _to_sqlite_value(item.get(c)) for c in WALLET_PAYMENT_COLS}
    row['cloud_id'] = item.get('id')

    # Normalise migration_status from the formatted message when it is raw or missing.
    m_status = str(row.get('migration_status') or '')
    fmt_msg = str(row.get('formatted_message') or '').lower()
    if 'migrated: yes' in fmt_msg or 'status: ✅ migrated' in fmt_msg:
        if not m_status.lower().startswith(('migrated', '✅ migrated')):
            row['migration_status'] = 'Migrated'
    elif 'migrated: no' in fmt_msg and m_status != 'Not Migrated':
        row['migration_status'] = 'Not Migrated'

    if not row['metrics_data'] or row['metrics_data'] == 'null':
        row['metrics_data'] = None
        syn = synthesize_token_indicators(row)
        row['metrics_data'] = json.dumps(syn) if syn else None
    return row


def _find_local_wallet_payment(cur, row):
    hit = cur.execute("SELECT id FROM wallet_payments WHERE cloud_id = ?", (row['cloud_id'],)).fetchone()
    if hit:
        return hit[0]
    if row.get('signature'):
        hit = cur.execute("SELECT id FROM wallet_payments WHERE signature = ?", (row['signature'],)).fetchone()
    else:
        # Payments without a signature: same CA and payer, saved locally but not yet linked.
        hit = cur.execute(
            "SELECT id FROM wallet_payments WHERE cloud_id IS NULL AND signature IS NULL "
            "AND ca IS ? AND sender_address IS ? ORDER BY id DESC LIMIT 1",
            (row.get('ca'), row.get('sender_address')),
        ).fetchone()
    return hit[0] if hit else None


def _merge_wallet_payments(items):
    rows = [r for r in (_prepare_wallet_payment(i) for i in items) if r and r.get('cloud_id') is not None]
    return _merge_cloud_rows('wallet_payments', rows, WALLET_PAYMENT_COLS, _WALLET_UPDATE_EXPRS, _find_local_wallet_payment)


def sync_wallet_payments_from_supabase(limit_records=SYNC_OVERLAP_ROWS, full_sync=False):
    """Pull new and recently updated wallet_payments from Supabase into the local cache,
    then back-fill older rows newest first."""
    total_synced = 0
    try:
        max_cloud_id = _max_cloud_id('wallet_payments')
        forward_done = max_cloud_id == 0  # empty cache: the backfill starts at the newest row
        start_id = 0 if full_sync else max(0, max_cloud_id - limit_records)
        if full_sync:
            _backfill_cursor.pop('wallet_payments', None)

        direct_url = os.getenv('DIRECT_URL') or os.getenv('DATABASE_URL')
        if direct_url and not forward_done:
            try:
                import psycopg2
                with psycopg2.connect(direct_url, connect_timeout=8) as pg_conn:
                    # Named cursor = server-side, so only one page is held in memory at a time.
                    with pg_conn.cursor(name='wallet_payments_sync') as pg_cur:
                        pg_cur.itersize = SYNC_PAGE_SIZE
                        pg_cur.execute(f"""
                            SELECT id, {', '.join(WALLET_PAYMENT_COLS)}
                            FROM wallet_payments
                            WHERE (id > %s OR (id >= %s AND (perf_checked_stage IS NULL OR perf_checked_stage < 3)))
                              AND token_name IS NOT NULL
                              AND TRIM(token_name) != ''
                              AND token_name NOT IN ('SOL', 'USDT', 'USDC', 'WSOL', 'Wrapped SOL', 'Unknown')
                              AND ca IS NOT NULL AND TRIM(ca) != ''
                              AND market_cap IS NOT NULL AND TRIM(market_cap) != '' AND UPPER(TRIM(market_cap)) != 'UNKNOWN'
                              AND age IS NOT NULL AND TRIM(age) != '' AND UPPER(TRIM(age)) != 'UNKNOWN'
                              AND dex_url IS NOT NULL AND TRIM(dex_url) != ''
                            ORDER BY id ASC
                        """, (-1 if full_sync else max_cloud_id, start_id))
                        names = ['id'] + WALLET_PAYMENT_COLS
                        while True:
                            batch = pg_cur.fetchmany(SYNC_PAGE_SIZE)
                            if not batch:
                                break
                            total_synced += _merge_wallet_payments(dict(zip(names, r)) for r in batch)
                forward_done = True
                if total_synced:
                    debug_log(f"[SUPABASE] Synced {total_synced} wallet_payments from Postgres (from cloud ID {start_id})")
            except Exception as pg_err:
                print(f"[SUPABASE] Direct Postgres wallet sync notice: {pg_err}", flush=True)

        if not supabase_client:
            return total_synced

        select = 'id,' + ','.join(WALLET_PAYMENT_COLS)
        if not forward_done:
            n = _sync_forward('wallet_payments', select, _merge_wallet_payments, start_id,
                              newest_local_id=None if full_sync else max_cloud_id)
            total_synced += n
            if n:
                debug_log(f"[SUPABASE] Synced {n} wallet_payments via REST (from cloud ID {start_id})")
        total_synced += _backfill('wallet_payments', select, _merge_wallet_payments)
    except Exception as e:
        print(f"[SUPABASE] wallet_payments sync error: {e}", flush=True)
    finally:
        if total_synced:
            hydrate_wallet_payments_indicators()
    return total_synced


DEX_VALIDATED_COLS = [
    "ca", "name", "platform", "market_cap", "age",
    "perf_5m", "perf_1h", "perf_6h", "perf_24h",
    "liquidity_usd", "volume_5m", "volume_1h", "volume_6h", "volume_24h",
    "status", "dex_url", "migration_status", "signal_type",
    "payment_timestamp", "order_status", "published_at", "fetched_at",
    "detection_seconds", "reason", "formatted_message", "created_at",
    "max_mc_1h", "peak_mult_1h", "min_mc_1h", "min_dd_1h_pct", "pre_peak_low_mc_1h", "pre_peak_dd_1h_pct", "path_1h",
    "max_mc_4h", "peak_mult_4h", "min_mc_4h", "min_dd_4h_pct", "pre_peak_low_mc_4h", "pre_peak_dd_4h_pct", "path_4h",
    "perf_checked_stage", "metrics_data",
]
_DEX_PERF_COLS = {
    "max_mc_1h", "peak_mult_1h", "min_mc_1h", "min_dd_1h_pct", "pre_peak_low_mc_1h", "pre_peak_dd_1h_pct", "path_1h",
    "max_mc_4h", "peak_mult_4h", "min_mc_4h", "min_dd_4h_pct", "pre_peak_low_mc_4h", "pre_peak_dd_4h_pct", "path_4h",
}
_DEX_UPDATE_EXPRS = {
    **{c: f"COALESCE(:{c}, {c})" for c in _DEX_PERF_COLS},
    "perf_checked_stage": "MAX(COALESCE(perf_checked_stage, 0), COALESCE(:perf_checked_stage, 0))",
    # A 'forwarded' status is sticky on either side.
    "status": "CASE WHEN status = 'forwarded' OR :status = 'forwarded' THEN 'forwarded' ELSE :status END",
}


def _find_local_dex_validated(cur, row):
    hit = cur.execute("SELECT id FROM dex_validated WHERE cloud_id = ?", (row['cloud_id'],)).fetchone()
    if hit:
        return hit[0]
    hit = cur.execute(
        "SELECT id FROM dex_validated WHERE cloud_id IS NULL AND ca IS ? AND signal_type IS ? "
        "AND payment_timestamp IS ? AND order_status IS ? LIMIT 1",
        (row.get('ca'), row.get('signal_type'), row.get('payment_timestamp'), row.get('order_status')),
    ).fetchone()
    return hit[0] if hit else None


def _merge_dex_validated(data):
    rows = []
    for item in data:
        if item.get('id') is None:
            continue
        row = {c: _to_sqlite_value(item.get(c)) for c in DEX_VALIDATED_COLS}
        row['cloud_id'] = item['id']
        rows.append(row)
    return _merge_cloud_rows('dex_validated', rows, DEX_VALIDATED_COLS, _DEX_UPDATE_EXPRS, _find_local_dex_validated)


def sync_dex_validated_from_supabase(full_sync=False):
    """Pull new and recently updated dex_validated rows from Supabase into the local cache.

    Incremental like wallet_payments: rows from (newest cloud id - overlap) onward,
    then older rows back-filled newest first a little at a time."""
    if not supabase_client:
        return 0
    total_synced = 0
    try:
        max_cloud_id = _max_cloud_id('dex_validated')
        if full_sync:
            _backfill_cursor.pop('dex_validated', None)
        if max_cloud_id or full_sync:
            start_id = 0 if full_sync else max(0, max_cloud_id - SYNC_OVERLAP_ROWS)
            total_synced += _sync_forward('dex_validated', '*', _merge_dex_validated, start_id,
                                          newest_local_id=None if full_sync else max_cloud_id)
        total_synced += _backfill('dex_validated', '*', _merge_dex_validated)
    except Exception as e:
        print(f"[SUPABASE] dex_validated sync error: {e}", flush=True)
    return total_synced


def push_to_supabase_table(table_name, record, on_conflict=None):
    """Helper to push a single record or upsert into Supabase"""
    if not supabase_client:
        return
    def _do_push():
        try:
            if on_conflict:
                supabase_client.table(table_name).upsert(record, on_conflict=on_conflict).execute()
            elif table_name == 'wallet_payments' and 'signature' in record and record.get('signature'):
                supabase_client.table(table_name).upsert(record, on_conflict='signature').execute()
            elif table_name == 'dex_validated':
                # Never overwrite an existing 'forwarded' status with 'detected' or 'skipped' in Supabase
                status_to_push = record.get('status')
                if status_to_push and status_to_push != 'forwarded':
                    try:
                        existing = supabase_client.table('dex_validated')\
                            .select('status')\
                            .eq('ca', record.get('ca'))\
                            .eq('signal_type', record.get('signal_type'))\
                            .eq('payment_timestamp', record.get('payment_timestamp'))\
                            .eq('order_status', record.get('order_status'))\
                            .limit(1)\
                            .execute()
                        if existing and existing.data and str(existing.data[0].get('status')).lower() == 'forwarded':
                            record['status'] = 'forwarded'
                    except Exception:
                        pass
                supabase_client.table(table_name).upsert(record, on_conflict='ca,signal_type,payment_timestamp,order_status').execute()
            else:
                supabase_client.table(table_name).upsert(record).execute()
        except Exception as e:
            print(f"[SUPABASE] Push error on {table_name}: {e}", flush=True)
    threading.Thread(target=_do_push, daemon=True).start()

def delete_from_supabase_table(table_name, key_col, key_val):
    """Helper to delete records from Supabase"""
    if not supabase_client:
        return
    def _do_delete():
        try:
            supabase_client.table(table_name).delete().eq(key_col, key_val).execute()
        except Exception as e:
            print(f"[SUPABASE] Delete error on {table_name}: {e}", flush=True)
    threading.Thread(target=_do_delete, daemon=True).start()

def _workflow_rules_payload(wf_id, rules_list):
    return [{
        'workflow_id': wf_id,
        'rule_type': rule.get('rule_type'),
        'search_text': rule.get('search_text'),
        'replace_text': rule.get('replace_text'),
        'time_min': rule.get('time_min'),
        'time_max': rule.get('time_max')
    } for rule in (rules_list or [])]


def save_workflow_to_supabase(wf_payload, rules_list, wf_id=None):
    """Persist a workflow to Supabase synchronously and return its cloud ID.

    The caller must not update SQLite or report success until this returns.
    Existing cloud data is restored on a failed update where possible.
    """
    if not supabase_client:
        raise RuntimeError("Supabase is not configured; workflow was not saved.")

    with workflow_sync_lock:
        if wf_id is None:
            # Older imports used explicit IDs without advancing Postgres's identity
            # sequence. Allocate from the actual cloud maximum and retry if another
            # writer claims the same ID concurrently.
            latest = supabase_client.table('workflows').select('id').order('id', desc=True).limit(1).execute()
            candidate_id = (latest.data[0]['id'] if latest.data else 0) + 1
            created = None
            for _ in range(5):
                try:
                    created = supabase_client.table('workflows').insert({
                        **wf_payload,
                        'id': candidate_id
                    }).execute()
                    break
                except Exception as exc:
                    if '23505' not in str(exc) and 'duplicate key' not in str(exc).lower():
                        raise
                    candidate_id += 1
            if not created or not created.data or created.data[0].get('id') is None:
                raise RuntimeError("Supabase could not allocate an ID for the new workflow.")
            wf_id = created.data[0]['id']
            try:
                cloud_rules = _workflow_rules_payload(wf_id, rules_list)
                if cloud_rules:
                    supabase_client.table('rules').insert(cloud_rules).execute()
            except Exception:
                supabase_client.table('workflows').delete().eq('id', wf_id).execute()
                raise
            return wf_id

        old_wf_res = supabase_client.table('workflows').select('*').eq('id', wf_id).execute()
        if not old_wf_res.data:
            raise RuntimeError(f"Workflow {wf_id} does not exist in Supabase.")
        old_wf = old_wf_res.data[0]
        old_rules = supabase_client.table('rules').select('*').eq('workflow_id', wf_id).execute().data or []

        try:
            supabase_client.table('workflows').update(wf_payload).eq('id', wf_id).execute()
            supabase_client.table('rules').delete().eq('workflow_id', wf_id).execute()
            cloud_rules = _workflow_rules_payload(wf_id, rules_list)
            if cloud_rules:
                supabase_client.table('rules').insert(cloud_rules).execute()
        except Exception:
            restore_wf = {key: value for key, value in old_wf.items() if key != 'id'}
            supabase_client.table('workflows').update(restore_wf).eq('id', wf_id).execute()
            supabase_client.table('rules').delete().eq('workflow_id', wf_id).execute()
            restore_rules = [
                {key: value for key, value in rule.items() if key != 'id'}
                for rule in old_rules
            ]
            if restore_rules:
                supabase_client.table('rules').insert(restore_rules).execute()
            raise
        return wf_id


def mirror_workflow_to_sqlite(wf_id, wf_payload, rules_list):
    """Refresh the local runtime cache only after Supabase confirms the save."""
    with db_lock:
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute("""
            INSERT INTO workflows (id, name, source_channel, source_channel_id, target_channel, target_channel_id, is_active)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                name=excluded.name,
                source_channel=excluded.source_channel,
                source_channel_id=excluded.source_channel_id,
                target_channel=excluded.target_channel,
                target_channel_id=excluded.target_channel_id,
                is_active=excluded.is_active
        """, (
            wf_id,
            wf_payload.get('name'),
            wf_payload.get('source_channel'),
            wf_payload.get('source_channel_id'),
            wf_payload.get('target_channel'),
            wf_payload.get('target_channel_id'),
            1 if wf_payload.get('is_active', True) else 0
        ))
        cursor.execute('DELETE FROM rules WHERE workflow_id=?', (wf_id,))
        for rule in rules_list or []:
            cursor.execute('''
                INSERT INTO rules (workflow_id, rule_type, search_text, replace_text, time_min, time_max)
                VALUES (?, ?, ?, ?, ?, ?)
            ''', (wf_id, rule.get('rule_type'), rule.get('search_text'), rule.get('replace_text'), rule.get('time_min'), rule.get('time_max')))
        conn.commit()

async def supabase_sync_loop():
    if not supabase_client:
        return
    print("[SUPABASE] Started background Supabase synchronization loop.", flush=True)
    await asyncio.sleep(2)
    try:
        await asyncio.to_thread(sync_from_supabase)
        print("[SUPABASE] Initial sync from Supabase complete.", flush=True)
    except Exception as e:
        print(f"[SUPABASE] Initial sync error: {e}", flush=True)

    while True:
        await asyncio.sleep(60)
        try:
            await asyncio.to_thread(sync_from_supabase)
        except Exception as e:
            print(f"[SUPABASE] Periodic sync error: {e}", flush=True)
