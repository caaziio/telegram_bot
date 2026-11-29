"""Shared token-name / word filter matching.

One implementation used by the data tables (as a SQLite function), the Outcomes
Lab and live workflow rules, so a filter behaves identically everywhere.

Filter text syntax (case-insensitive):
    pepe, doge        list (comma, | or newline separated); each entry is a whole word
    "pep"             quoted entry: matches anywhere inside the text (substring)
    pepe*  *inu       wildcards: * matches any characters, the whole name must fit
    =Pepe Coin        exact full name
    regex:^pepe       advanced regular expression
Legacy filters keep working:
    token_name_filter:{"exact": [...], "contains": [...]}   (workflow editor format)
    a bare regex such as ^pepe, \\bai\\b, [0-9]+ or (pepe|doge) (detected by regex-only
    syntax; $ ( ) + ? alone are literal, so "$WIF" or "Trump (Official)" match as names)
An empty filter or ".*" matches everything.
"""

import json
import re
from functools import lru_cache

TOKEN_NAME_FILTER_PREFIX = 'token_name_filter:'
REGEX_PREFIX = 'regex:'
# Characters that only make sense in a regex; their presence marks a legacy regex filter.
# $ ( ) + ? are NOT on this list: they appear in real token names ("$WIF",
# "Trump (Official)", "AI+"), so on their own they are matched literally.
_LEGACY_REGEX_CHARS = set('^\\[]{}')
# "(pepe|doge)" is a regex group even without the characters above.
_ALTERNATION_GROUP = re.compile(r'\([^()]*\|[^()]*\)')


def _looks_like_legacy_regex(text):
    return (
        any(ch in _LEGACY_REGEX_CHARS for ch in text)
        or '.*' in text
        or '.+' in text
        or bool(_ALTERNATION_GROUP.search(text))
    )


class TextFilter:
    __slots__ = ('raw', 'empty', 'exact', 'terms', 'regex', 'error')

    def __init__(self, raw):
        self.raw = raw
        self.empty = False
        self.exact = []      # casefolded full-text values
        self.terms = []      # (kind, value): kind in {'word', 'substring', 'glob'}
        self.regex = None    # compiled pattern
        self.error = None    # message when an advanced regex is invalid

    def describe(self):
        if self.empty:
            return 'any'
        if self.regex is not None or self.error:
            return f"regex {self.raw}"
        parts = [f'={e}' for e in self.exact] + [v if k != 'substring' else f'"{v}"' for k, v in self.terms]
        return ', '.join(parts)


def _list_items(text):
    return [item.strip() for item in re.split(r'[,|\n]+', text) if item.strip()]


def _add_list_item(f, item):
    if len(item) >= 2 and item[0] == item[-1] == '"':
        literal = item[1:-1].strip()
        if literal:
            f.terms.append(('substring', literal.casefold()))
    elif item.startswith('='):
        literal = item[1:].strip().strip('"').strip()
        if literal:
            f.exact.append(literal.casefold())
    elif '*' in item:
        f.terms.append(('glob', item.casefold()))
    else:
        f.terms.append(('word', item.casefold()))
        # "$WIF" is how tickers are written; also match the bare "WIF".
        if item.startswith('$') and len(item) > 1:
            f.terms.append(('word', item[1:].casefold()))


def _compile_regex(f, pattern):
    try:
        f.regex = re.compile(pattern, re.IGNORECASE)
    except re.error as e:
        f.error = f"Invalid regex: {e}"
        # Fall back to a literal substring so a typo never crashes processing.
        f.terms.append(('substring', pattern.casefold()))


@lru_cache(maxsize=512)
def parse_text_filter(raw):
    """Parse filter text into a TextFilter (cached; filters are immutable)."""
    text = str(raw or '').strip()
    f = TextFilter(text)
    if not text or text == '.*':
        f.empty = True
        return f

    if text.startswith(TOKEN_NAME_FILTER_PREFIX):
        try:
            data = json.loads(text[len(TOKEN_NAME_FILTER_PREFIX):]) or {}
        except (TypeError, ValueError):
            data = {}
        for value in data.get('exact', []) or []:
            entry = str(value).strip()
            if len(entry) >= 2 and entry[0] == entry[-1] == '"':
                entry = entry[1:-1]
            if entry.strip():
                f.exact.append(entry.strip().casefold())
        for value in data.get('contains', []) or []:
            entry = str(value)
            if len(entry) >= 2 and entry[0] == entry[-1] == '"':
                if entry[1:-1]:
                    f.terms.append(('substring', entry[1:-1].casefold()))
            elif entry.strip():
                f.terms.append(('word', entry.strip().casefold()))
        if not f.exact and not f.terms:
            f.empty = True
        return f

    if text.lower().startswith(REGEX_PREFIX):
        body = text[len(REGEX_PREFIX):].strip()
        if not body:
            f.empty = True
        else:
            _compile_regex(f, body)
        return f

    if _looks_like_legacy_regex(text):
        _compile_regex(f, text)
        return f

    for item in _list_items(text):
        _add_list_item(f, item)
    if not f.exact and not f.terms:
        f.empty = True
    return f


def _glob_to_regex(glob):
    return '^' + '.*'.join(re.escape(part) for part in glob.split('*')) + '$'


def text_filter_matches(raw_filter, text):
    """True if ``text`` matches the filter. Multi-line text is checked line by line
    for exact names and wildcards (e.g. "name\\nsymbol")."""
    f = raw_filter if isinstance(raw_filter, TextFilter) else parse_text_filter(raw_filter)
    if f.empty:
        return True
    value = str(text or '')
    folded = value.casefold()
    lines = [ln.strip() for ln in folded.split('\n') if ln.strip()] or ['']

    if f.regex is not None and f.regex.search(value):
        return True
    if f.exact and any(ln in f.exact for ln in lines):
        return True
    for kind, term in f.terms:
        if kind == 'substring':
            if term in folded:
                return True
        elif kind == 'word':
            if re.search(rf'(?<!\w){re.escape(term)}(?!\w)', folded):
                return True
        elif kind == 'glob':
            pattern = _glob_to_regex(term)
            if any(re.match(pattern, ln) for ln in lines):
                return True
    return False


def text_filter_error(raw_filter):
    """Human-readable problem with the filter text, or None."""
    return parse_text_filter(raw_filter).error


def sqlite_text_filter_match(raw_filter, text):
    """SQLite function: text_filter_match(filter, text) -> 1/0."""
    try:
        return 1 if text_filter_matches(raw_filter, text) else 0
    except Exception:
        return 0


def token_own_text(name=None, symbol=None):
    """The token's own searchable text for word filters on bot-generated signals:
    name and symbol only - never the bot's message template, contract address or links."""
    return '\n'.join(str(v).strip() for v in (name, symbol) if v and str(v).strip())
