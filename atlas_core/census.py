"""What the documents state, recorded for the whole collection.

Search answers "where is this said". The census answers "how many", "which"
and "what is missing": every front-matter field, link, date, capitalised name
and relation cue found in the indexed text is stored with the byte range of
the characters that state it, so a count is a number of rows and every row can
be read back. Extraction is deterministic pattern matching, no model.

A row asserts that those characters are there. It does not assert what they
mean: a capitalised word is a candidate name, a cue sentence is a candidate
exception. Output says which is which.
"""
from __future__ import annotations

import bisect
from datetime import date
import hashlib
import json
import posixpath
import re
import unicodedata
from urllib.parse import unquote

from .common import STOP
from .extract import CODE
from .relations import MARKDOWN_LINK, analyze, sentence_spans

# Raised when the extraction rules change: the next update then rebuilds the census
# from the normalized text it already holds, without reading the sources again.
VERSION = '1'
FRONT_MATTER_FILES = {'.md', '.markdown', '.mdx', '.qmd', '.rmd', '.txt'}
# Formats whose text is not prose: links and dates are still recorded, names and cues are not.
STRUCTURED = CODE | set('.json .yaml .yml .toml .xml .csv .tsv .ini .cfg .conf .ipynb .xlsx .ods .css .lock .log'.split())
MAX_HEAD = 65536
MAX_LINE = 1 << 20
MAX_VALUE = 400
MAX_NAMES_PER_SOURCE = 250000
DOC_DATE_KEYS = {'date', 'data', 'created', 'creato', 'created_at', 'day', 'giorno', 'published', 'pubblicato',
                 'data-documento', 'data_documento', 'document-date', 'document_date'}

WIKILINK = re.compile(r'!?\[\[([^\[\]|#\n]{1,300}?)(#[^\[\]|\n]{0,300})?(?:\|([^\[\]\n]{0,300}))?\]\]')
QUOTES = frozenset(('"', "'", '`'))  # never part of a wikilink target: [["a", "b"]] is code
URL = re.compile(r'https?://[^\s<>()\[\]"\']+')
SCHEME = re.compile(r'[a-z][a-z0-9+.-]*:', re.I)
TAG = re.compile(r'(?<![\w/#&])#([^\W\d_][\w/-]{1,60})')
FENCE = re.compile(r'^ {0,3}(`{3,}|~{3,})')

_MONTH_NAMES = ('january february march april may june july august september october november december',
                'gennaio febbraio marzo aprile maggio giugno luglio agosto settembre ottobre novembre dicembre',
                'jan feb mar apr may jun jul aug sep oct nov dec', 'gen feb mar apr mag giu lug ago set ott nov dic')
MONTHS = {name: number for names in _MONTH_NAMES for number, name in enumerate(names.split(), 1)} | {'sept': 9}
_MONTH = '|'.join(sorted(MONTHS, key=len, reverse=True))
_YEAR = r'(?:19|20)\d{2}'
DATE_PATTERNS = [
    ('ymd', re.compile(r'(?<![\w/-])(\d{4})[-/](\d{1,2})[-/](\d{1,2})(?![\d/-])')),
    ('dmy', re.compile(r'(?<![\w/.-])(\d{1,2})[/.-](\d{1,2})[/.-](\d{4})(?![\w/-])')),
    ('d_month_y', re.compile(r'(?<!\w)(\d{1,2})(?:º|°|st|nd|rd|th)?\s+(%s)\.?,?\s+(\d{4})(?!\w)' % _MONTH, re.I)),
    ('month_d_y', re.compile(r'(?<!\w)(%s)\.?\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(\d{4})(?!\w)' % _MONTH, re.I)),
    ('month_y', re.compile(r'(?<!\w)(%s)\.?\s+(?:del\s+|of\s+)?(\d{4})(?!\w)' % _MONTH, re.I)),
    ('ym', re.compile(r'(?<![\w/-])(\d{4})-(\d{2})(?!\d)(?!-\d)')),
    ('range', re.compile(r'(?<![\w.,/-])(%s)\s?[-–—/]\s?(%s)(?![\w/-]|[.,]\d)' % (_YEAR, _YEAR))),
    ('year', re.compile(r'(?<![\w.,/-])(%s)(?![\w/-]|[.,]\d)' % _YEAR)),
]
_HAS_YEAR = re.compile(r'\d{4}')

_WORD = re.compile(r"[^\W\d_][^\W_]*(?:-[^\W\d_][^\W_]*)*")
CALENDAR = set(_MONTH_NAMES[0].split() + _MONTH_NAMES[1].split()
               + 'monday tuesday wednesday thursday friday saturday sunday'.split()
               + 'lunedi martedi mercoledi giovedi venerdi sabato domenica'.split())
_ROMAN = re.compile(r'[IVX]+')
_OPENERS = ' \t"\'“”‘’«»([{*_~`'
_ENDERS = '.!?:;…|>#•·–—-'
_BULLET = re.compile(r'(?:^|\s)\d{1,3}[.)]$')


def digest(raw: bytes) -> str:
    """Short SHA-256 kept with a row; the full hash is recomputed when the row is read."""
    return hashlib.sha256(raw).hexdigest()[:16]


def _plain(word):
    if word.isascii():
        return word.casefold()
    return ''.join(c for c in unicodedata.normalize('NFKD', word.casefold()) if not unicodedata.combining(c))


def _blank(text, spans):
    """Same length, the given character spans replaced by spaces."""
    if not spans:
        return text
    out, position = [], 0
    for start, end in sorted(spans):
        if start < position:
            continue
        out += [text[position:start], ' ' * (end - start)]
        position = end
    out.append(text[position:])
    return ''.join(out)


def _unquote(value):
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in '"\'':
        return value[1:-1]
    return value


def _split_inline(value):
    """Items of `[a, "b, c", d]`, quotes respected."""
    items, current, quote = [], '', ''
    for char in value[1:-1]:
        if quote:
            current += char
            if char == quote:
                quote = ''
        elif char in '"\'':
            quote = char
            current += char
        elif char == ',':
            items.append(current)
            current = ''
        else:
            current += char
    items.append(current)
    return [_unquote(item) for item in items if item.strip()]


def front_matter(text):
    """Fields of a leading `---` block: (rows, character offset where the block ends).

    Understood: `key: value`, `key: [a, b]` and `key:` followed by `- item`
    lines. Nested maps and multi-line scalars are skipped, never guessed.
    A block that is not closed is not front matter.
    """
    lines = text.split('\n')
    if not lines or lines[0].rstrip('\r ') != '---':
        return [], 0
    rows, position, pending, current = [], len(lines[0]) + 1, None, None

    def close_pending():
        if pending:
            rows.append(pending)

    for line in lines[1:]:
        start, end = position, position + len(line.rstrip('\r'))
        position += len(line) + 1
        body = line.rstrip('\r')
        if body.rstrip() in ('---', '...'):
            close_pending()
            return rows, min(position, len(text))
        stripped = body.strip()
        if not stripped or stripped.startswith('#'):
            continue
        indent = len(body) - len(body.lstrip())
        item = re.match(r'-\s+(.*)$', stripped)
        if item is not None and current is not None:
            pending = None
            rows.append({'key': current, 'value': _unquote(item.group(1)), 'line': start, 'start': start + indent,
                         'end': end, 'list': True})
            continue
        field = re.match(r'([^\W\d][\w .-]*?)\s*:(?:\s+(.*))?$', body) if indent == 0 else None
        if field is None:
            continue
        close_pending()
        pending = None
        key, value = field.group(1), (field.group(2) or '').strip()
        current = key
        row = {'key': key, 'value': '', 'line': start, 'start': start, 'end': end, 'list': False}
        if not value:
            pending = row
        elif value.startswith('[') and value.endswith(']'):
            rows += [row | {'value': item, 'list': True} for item in _split_inline(value)]
        else:
            rows.append(row | {'value': _unquote(value)})
    return [], 0


def find_links(line, wikilinks=True):
    """Wikilinks, Markdown links and bare web addresses of one line, in order.

    `[["a", "b"]]` is code, not a link: a wikilink target holds no quotes, and
    wikilinks are looked for only where `wikilinks` is true (notes, not Office files or code).
    """
    found, taken = [], []
    for match in WIKILINK.finditer(line) if wikilinks else ():
        target = match.group(1).strip()
        if target and QUOTES.isdisjoint(target):
            found.append({'key': 'wikilink', 'value': target, 'text': (match.group(3) or '').strip(),
                          'anchor': (match.group(2) or '')[1:].strip(), 'start': match.start(), 'end': match.end(),
                          'keep': match.span(3) if match.group(3) else None})
            taken.append(match.span())
    for match in MARKDOWN_LINK.finditer(line):
        if any(a <= match.start() < b for a, b in taken):
            continue
        target = unquote(match.group(2))
        found.append({'key': 'url' if SCHEME.match(target) else 'markdown', 'value': target, 'text': match.group(1).strip(),
                      'anchor': '', 'start': match.start(), 'end': match.end(), 'keep': match.span(1)})
        taken.append(match.span())
    for match in URL.finditer(line):
        if any(a <= match.start() < b for a, b in taken):
            continue
        value = match.group(0).rstrip('.,;:!?…')
        found.append({'key': 'url', 'value': value, 'text': '', 'anchor': '', 'start': match.start(),
                      'end': match.start() + len(value), 'keep': None})
    return sorted(found, key=lambda item: item['start'])


def _addresses(line, links):
    """The line with link targets blanked: an address is not a statement of a date or a name."""
    spans = []
    for link in links:
        if link['keep'] is None:
            spans.append((link['start'], link['end']))
        else:
            spans += [(link['start'], link['keep'][0]), (link['keep'][1], link['end'])]
    return _blank(line, spans)


def _iso(year, month=None, day=None):
    try:
        year = int(year)
        if not 1000 <= year <= 2199:
            return None
        if month is None:
            return f'{year:04d}'
        month = int(month)
        if day is None:
            return f'{year:04d}-{month:02d}' if 1 <= month <= 12 else None
        return date(year, month, int(day)).isoformat()
    except ValueError:
        return None


def find_dates(line, links=None):
    """Dates as written, with their precision: day, month or year. Day-first for 03/02/2024."""
    if not _HAS_YEAR.search(line):
        return []
    work = _addresses(line, find_links(line) if links is None else links)
    found = []
    for name, pattern in DATE_PATTERNS:
        used = []
        for match in pattern.finditer(work):
            g = match.groups()
            if name == 'range':
                found += [{'key': 'year', 'value': g[i], 'text': g[i], 'start': match.start(i + 1), 'end': match.end(i + 1)}
                          for i in (0, 1)]
                used.append(match.span())
                continue
            if name == 'ymd':
                value, precision = _iso(g[0], g[1], g[2]), 'day'
            elif name == 'dmy':
                day, month = (g[1], g[0]) if int(g[1]) > 12 >= int(g[0]) else (g[0], g[1])
                value, precision = _iso(g[2], month, day), 'day'
            elif name == 'd_month_y':
                value, precision = _iso(g[2], MONTHS[g[1].casefold()], g[0]), 'day'
            elif name == 'month_d_y':
                value, precision = _iso(g[2], MONTHS[g[0].casefold()], g[1]), 'day'
            elif name == 'month_y':
                value, precision = _iso(g[1], MONTHS[g[0].casefold()]), 'month'
            elif name == 'ym':
                value, precision = _iso(g[0], g[1]), 'month'
            else:
                value, precision = _iso(g[0]), 'year'
            if value is None:
                continue
            found.append({'key': precision, 'value': value, 'text': match.group(0), 'start': match.start(), 'end': match.end()})
            used.append(match.span())
        work = _blank(work, used)
    return sorted(found, key=lambda item: item['start'])


def _is_name_word(word, first):
    if len(word) < 2 or not word[0].isupper():
        return False
    plain = _plain(word)
    if plain in STOP:
        return False
    return not first or (plain not in CALENDAR and not _ROMAN.fullmatch(word))


def _sentence_start(before):
    before = before.rstrip(_OPENERS)
    return not before or before[-1] in _ENDERS or bool(_BULLET.search(before))


def find_names(line, links=None, lowercase=None):
    """Capitalised words and short runs of them. `mid` is true inside a sentence.

    A word that opens a sentence is capitalised whatever it is, so only a
    capital seen inside a sentence suggests a proper noun. `lowercase`, when
    given, collects the words written in lower case.
    """
    work = _addresses(line, find_links(line) if links is None else links)
    words = list(_WORD.finditer(work))
    found, index = [], 0
    while index < len(words):
        match = words[index]
        word = match.group(0)
        if not _is_name_word(word, True):
            if lowercase is not None and word[0].islower():
                lowercase.add(_plain(word))
            index += 1
            continue
        last, count, step = match, 1, index + 1
        while step < len(words) and count < 4:
            gap = work[last.end():words[step].start()]
            if gap != ' ' or not _is_name_word(words[step].group(0), False):
                break
            last, count, step = words[step], count + 1, step + 1
        found.append({'value': work[match.start():last.end()], 'mid': not _sentence_start(work[:match.start()]),
                      'start': match.start(), 'end': last.end()})
        index = step
    return found


def find_tags(line):
    return [{'value': m.group(1), 'start': m.start(), 'end': m.end()} for m in TAG.finditer(line)
            if not re.fullmatch(r'[0-9a-fA-F]{3}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8}', m.group(1))]


FILE_DATES = [('ymd', re.compile(r'(?<!\d)(\d{4})[-_.](\d{2})[-_.](\d{2})(?!\d)')),
              ('dmy', re.compile(r'(?<!\d)(\d{2})[-_.](\d{2})[-_.](\d{4})(?!\d)')),
              ('ymd', re.compile(r'(?<!\d)(\d{4})(\d{2})(\d{2})(?!\d)')),
              ('ym', re.compile(r'(?<!\d)(\d{4})[-_.](\d{2})(?!\d)'))]


def file_date(path):
    """A date in a file name: 2024-03-12.md, notes_2024-03-12.txt, 12-03-2024 call.md, 20240312.md, 2024-03.md."""
    stem = posixpath.splitext(posixpath.basename(path))[0]
    for order, pattern in FILE_DATES:
        for match in pattern.finditer(stem):
            parts = match.groups()
            value = (_iso(*parts) if order in ('ymd', 'ym') else _iso(parts[2], parts[1], parts[0]))
            if value:
                return {'key': 'month' if order == 'ym' else 'day', 'value': value, 'text': match.group(0)}
    return None


class _Bytes:
    """Byte offsets of character positions in one line, computed in one pass."""

    def __init__(self, line, base):
        self.line, self.base, self.ascii = line, base, line.isascii()
        self.char, self.byte = 0, 0

    def at(self, position):
        if self.ascii:
            return self.base + position
        if position < self.char:
            self.char, self.byte = 0, 0
        self.byte += len(self.line[self.char:position].encode('utf-8'))
        self.char = position
        return self.base + self.byte


def _char_boundary(raw):
    """Length of the longest prefix that does not cut a UTF-8 character."""
    cut = len(raw)
    while cut > 0 and (raw[cut - 1] & 0xC0) == 0x80:
        cut -= 1
    if cut > 0 and raw[cut - 1] >= 0xC0:
        cut -= 1
    return cut or len(raw)


def index_source(db, sid, path, cache_path):
    """Record what one source states. Called inside the transaction that indexes it."""
    passages = db.execute("SELECT id,start FROM nodes WHERE sid=? AND kind='passage' ORDER BY start", (sid,)).fetchall()
    if not passages:
        return 0
    starts = [p['start'] for p in passages]
    suffix = posixpath.splitext(path)[1].lower()
    prose, markdown = suffix not in STRUCTURED, suffix in ('.md', '.markdown', '.mdx', '.qmd', '.rmd')
    notes = suffix in FRONT_MATTER_FILES
    rows = []

    def add(facet, key, value, start, end, raw, via='', num=1, mid=0, extra=None):
        node = passages[max(0, bisect.bisect_right(starts, start) - 1)]['id']
        rows.append((sid, node, facet, key, value[:MAX_VALUE], via, '', num, mid, start, end,
                     digest(raw) if raw else '', json.dumps(extra, ensure_ascii=False, separators=(',', ':')) if extra else '{}'))

    front_end, via_by_line, document_date = 0, {}, None
    if suffix in FRONT_MATTER_FILES:
        with cache_path.open('rb') as stream:
            head = stream.read(MAX_HEAD)
        head = head[:_char_boundary(head)].decode('utf-8', errors='ignore')
        fields, end_char = front_matter(head)
        offsets = _Bytes(head, 0)
        front_end = len(head[:end_char].encode('utf-8'))
        for field in fields:
            via_by_line[offsets.at(field['line'])] = field['key']
            a, b = offsets.at(field['start']), offsets.at(field['end'])
            raw = head[field['start']:field['end']].encode('utf-8')
            add('field', field['key'], field['value'], a, b, raw, extra={'list': True} if field['list'] else None)
            if document_date is None and field['key'].casefold() in DOC_DATE_KEYS:
                stated = find_dates(field['value'], [])
                if stated:
                    document_date = ('frontmatter:' + field['key'], stated[0], a, b, raw)
    if document_date is None:
        named = file_date(path)
        if named:
            document_date = ('filename', named, 0, 0, b'')
    if document_date:
        origin, item, a, b, raw = document_date
        add('docdate', origin, item['value'], a, b, raw, extra={'precision': item['key'], 'text': item['text']})

    names, lowercase, fence, body_marked, offset, flushed = {}, set(), None, not front_end, 0, []

    def flush_names(whole_source):
        inside = {}
        for (node, value), entry in names.items():
            inside[value] = inside.get(value, 0) + entry[1]
        for (node, value), (count, mid, a, b, piece) in names.items():
            # A single word capitalised only where every word is, and also written in
            # lower case in this document, is an ordinary word.
            if whole_source and not inside[value] and ' ' not in value and _plain(value) in lowercase:
                continue
            add('name', '', value, a, b, piece, num=count, mid=mid)
        names.clear()
        flushed.append(True)

    with cache_path.open('rb') as stream:
        while True:
            raw = stream.readline(MAX_LINE)
            if not raw:
                break
            if len(raw) == MAX_LINE and not raw.endswith(b'\n'):
                cut = _char_boundary(raw)
                stream.seek(cut - len(raw), 1)
                raw = raw[:cut]
            begin, offset = offset, offset + len(raw)
            try:
                text = raw.decode('utf-8').rstrip('\r\n')
            except UnicodeDecodeError:
                continue
            if not text.strip():
                continue
            in_front = begin < front_end
            if not body_marked and not in_front:
                body_marked = True
                first = begin + len(text[:len(text) - len(text.lstrip())].encode('utf-8'))
                add('body', '', '', first, first, b'')
            if markdown and not in_front:
                mark = FENCE.match(text)
                if mark:
                    char = mark.group(1)[0]
                    if fence is None:
                        fence = (char, len(mark.group(1)))
                    elif char == fence[0] and len(mark.group(1)) >= fence[1]:
                        fence = None
                    continue
            at = _Bytes(text, begin)
            via = via_by_line.get(begin, '') if in_front else ''
            links = find_links(text, notes) if ('[' in text or '://' in text) else []
            events = [('link', item) for item in links] + [('date', item) for item in find_dates(text, links)]
            if prose and not in_front and fence is None:
                events += [('name', item) for item in find_names(text, links, lowercase)]
                if '#' in text:
                    events += [('tag', item) for item in find_tags(text)]
                for a, b in sentence_spans(text):
                    found = analyze(text[a:b])
                    if found:
                        events.append(('cue', {'start': a, 'end': b, 'value': found['cue'], 'key': found['relation'],
                                               'extra': {'kind': found['kind'], 'negated': found['negated']}}))
            for kind, item in sorted(events, key=lambda event: event[1]['start']):
                a = at.at(item['start'])
                piece = text[item['start']:item['end']].encode('utf-8')
                b = a + len(piece)
                if kind == 'link':
                    add('link', item['key'], item['value'], a, b, piece, via=via,
                        extra={k: item[k] for k in ('text', 'anchor') if item[k]} or None)
                elif kind == 'date':
                    add('date', item['key'], item['value'], a, b, piece, via=via)
                elif kind == 'tag':
                    add('field', 'tags', item['value'], a, b, piece, extra={'inline': True})
                elif kind == 'cue':
                    add('cue', item['key'], item['value'], a, b, piece, extra=item['extra'])
                else:
                    if len(names) >= MAX_NAMES_PER_SOURCE:
                        flush_names(False)  # bounded memory on a huge source: every row kept, none filtered
                    node = passages[max(0, bisect.bisect_right(starts, a) - 1)]['id']
                    entry = names.setdefault((node, item['value']), [0, 0, a, b, piece])
                    entry[0] += 1
                    entry[1] += item['mid']
    flush_names(not flushed)
    db.executemany('INSERT INTO census(sid,node,facet,key,value,via,state,num,mid,start,end,digest,extra) '
                   'VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)', rows)
    return len(rows)


class Resolver:
    """Which indexed source a link names. One rule, shared by the census and the graph.

    A Markdown link is a path relative to the citing file. A wikilink names a
    file by name, with or without folders and extension. A name carried by
    several files resolves only to the one in the citing file's own folder;
    otherwise it is ambiguous and is reported, never guessed.
    """

    def __init__(self, sources, aliases=None):
        self.by_path, self.by_fold, self.by_name, self.by_stem = {}, {}, {}, {}
        self.aliases = dict(aliases or {})
        for sid, path in sources:
            self.by_path[path] = sid
            self.by_fold.setdefault(path.casefold(), []).append((sid, path))
            name = posixpath.basename(path).casefold()
            self.by_name.setdefault(name, []).append((sid, path))
            self.by_stem.setdefault(posixpath.splitext(name)[0], []).append((sid, path))

    def _canonical(self, sid):
        return self.aliases.get(sid, sid) if sid is not None else None

    def _exact(self, path):
        if path in self.by_path:
            return self._canonical(self.by_path[path])
        same = self.by_fold.get(path.casefold(), [])
        mapped = {self._canonical(s) for s, _ in same}
        return next(iter(mapped)) if len(mapped) == 1 else None

    def resolve(self, key, value, source_path):
        if key == 'url':
            return 'external', None
        folder = posixpath.dirname(source_path)
        if key == 'markdown':
            target = value.lstrip('/') if value.startswith('/') else posixpath.normpath(posixpath.join(folder, value))
            if target.startswith('..'):
                return 'missing', None
            sid = self._exact(target)
            if sid is None and not posixpath.splitext(target)[1]:
                sid = self._exact(target + '.md')
            return ('resolved', sid) if sid is not None else ('missing', None)
        wanted = value.replace('\\', '/').strip('/').casefold()
        if '/' in wanted:
            candidates = [item for folded, items in self.by_fold.items() for item in items
                          if any(folded == w or folded.endswith('/' + w) for w in (wanted, wanted + '.md'))]
        else:
            candidates = list(self.by_name.get(wanted, ())) or list(self.by_stem.get(wanted, ()))
            pages = [c for c in candidates if posixpath.splitext(c[1])[1].lower() in ('.md', '.markdown', '.mdx')]
            if len(pages) == 1:
                candidates = pages
        if len(candidates) > 1:
            near = [c for c in candidates if posixpath.dirname(c[1]) == folder]
            if len(near) == 1:
                candidates = near
        mapped = sorted({self._canonical(c[0]) for c in candidates})
        if len(mapped) == 1:
            return 'resolved', mapped[0]
        return ('ambiguous', None) if mapped else ('missing', None)


def refresh(db, index, done=()):
    """Rebuild the census of sources that were not indexed in this run, from their stored text."""
    count = 0
    for source in db.execute("SELECT id,path,cache FROM sources WHERE status IN ('ok','vuoto') AND cache IS NOT NULL").fetchall():
        if source['id'] in done:
            continue
        db.execute('DELETE FROM census WHERE sid=?', (source['id'],))
        cache = index / source['cache']
        if cache.is_file():
            index_source(db, source['id'], source['path'], cache)
            count += 1
    return count


def resolve_links(db):
    """Point every stated link at its source, for the whole collection, after an index build."""
    sources = db.execute('SELECT id,path FROM sources').fetchall()
    sid_by_path = {s['path']: s['id'] for s in sources}
    row_aliases = db.execute("SELECT value FROM meta WHERE key='twin_aliases'").fetchone()
    raw_aliases = json.loads(row_aliases[0]) if row_aliases else {}
    aliases = {sid_by_path[p]: sid_by_path[t] for p, t in raw_aliases.items() if p in sid_by_path and t in sid_by_path}
    resolver = Resolver(((s['id'], s['path']) for s in sources), aliases=aliases)
    path_of = {s['id']: s['path'] for s in sources}
    cache, changes = {}, []
    for row in db.execute("SELECT id,sid,key,value,state,target FROM census WHERE facet='link'").fetchall():
        where = (row['key'], row['value'], posixpath.dirname(path_of[row['sid']]))
        if where not in cache:
            cache[where] = resolver.resolve(row['key'], row['value'], path_of[row['sid']])
        if cache[where] != (row['state'], row['target']):
            changes.append((*cache[where], row['id']))
    db.executemany('UPDATE census SET state=?,target=? WHERE id=?', changes)
    return len(changes)
