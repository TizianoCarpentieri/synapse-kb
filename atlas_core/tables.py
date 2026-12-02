"""Streaming, domain-agnostic tabular ingestion and querying in `_atlas/tables.sqlite`.

Large CSV, TSV and XLSX files are ingested in bounded-memory batches into a
dedicated SQLite database beside `atlas.sqlite`, keeping prose chunking and
lexical dependency graphs fast and compact. Raw cell text is stored verbatim;
validated numeric/ISO-date shadow columns back exact range filters and stats.
"""
from __future__ import annotations

from collections import Counter, defaultdict
import csv
from datetime import date, datetime, timedelta
import fnmatch
import hashlib
from itertools import combinations
import json
import os
from pathlib import Path, PurePosixPath
import posixpath
import re
import sqlite3
import sys
import tempfile
import time
import unicodedata
import zipfile
from xml.etree import ElementTree as ET

from .common import (DOMAIN_GENERIC, SNAPSHOT_FOLDERS, AtlasError, clean, digest,
                     in_snapshot_folder, json_text, query_words, stem_prefix)
from .extract import R, S, archive, encoding as detect_encoding, relationships, xml as read_xml

TABLES_DB = 'tables.sqlite'
SCHEMA_VERSION = '1'
# Version of `table_vocab`, the term -> table pre-index the consult probe reads first.
VOCAB_VERSION = '1'
TABULAR_EXTS = frozenset({'.csv', '.tsv', '.xlsx', '.xls'})
DEFAULT_MIN_ROWS = 200
DEFAULT_MIN_BYTES = 512 * 1024
MAX_FILTER_DISTINCT = 500
SHARED_STRINGS_SPILL_BYTES = 8 * 1024 * 1024
BATCH_SIZE = 10000

_LEADING_ZERO_RE = re.compile(r'^[+-]?0\d+$')
_INT_RE = re.compile(r'^[+-]?\d+$')
_REAL_DOT_RE = re.compile(r'^[+-]?\d+(?:\.\d+)?$')
_REAL_COMMA_RE = re.compile(r'^[+-]?\d+,\d{1,6}$')
_ISO_DATE_RE = re.compile(r'^(\d{4})[-/](\d{1,2})[-/](\d{1,2})(?:[T ](\d{2}:\d{2}(?::\d{2})?))?$')
_DMY_DATE_RE = re.compile(r'^(\d{1,2})[/-](\d{1,2})[/-](\d{4})$')
_CELL_REF_RE = re.compile(r'^([A-Za-z]+)')
_GENERIC_JOIN_COLS = frozenset({
    'name', 'nome', 'title', 'titolo', 'value', 'valore', 'note', 'notes',
    'description', 'descrizione', 'type', 'tipo', 'status', 'stato',
    'date', 'data', 'created_at', 'updated_at', 'price', 'prezzo', 'amount',
    'importo', 'count', 'total', 'totale', 'currency', 'valuta', 'unit', 'unita',
    'url', 'link', 'comment', 'comments', 'flag', 'active', 'enabled',
})
_EXCEL_DATE_FMT_IDS = (
    set(range(14, 23)) | set(range(27, 37)) | set(range(45, 48))
    | set(range(50, 59)) | set(range(67, 72))
)

META_SQL = '''
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS tables_catalog (
    name TEXT PRIMARY KEY,
    data_table TEXT NOT NULL,
    fts_table TEXT,
    source_path TEXT NOT NULL,
    source_sha TEXT NOT NULL,
    sheet TEXT NOT NULL DEFAULT '',
    row_count INTEGER NOT NULL,
    col_count INTEGER NOT NULL,
    header_row INTEGER NOT NULL DEFAULT 1,
    delimiter TEXT NOT NULL DEFAULT '',
    encoding TEXT NOT NULL DEFAULT 'utf-8',
    primary_key_cols TEXT NOT NULL DEFAULT '[]',
    warnings TEXT NOT NULL DEFAULT '[]',
    built_at TEXT NOT NULL,
    is_snapshot INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS table_columns (
    table_name TEXT NOT NULL,
    ord INTEGER NOT NULL,
    col_name TEXT NOT NULL,
    original_name TEXT NOT NULL,
    inferred_type TEXT NOT NULL,
    has_shadow INTEGER NOT NULL DEFAULT 0,
    distinct_count INTEGER NOT NULL DEFAULT 0,
    null_count INTEGER NOT NULL DEFAULT 0,
    non_numeric_rows INTEGER NOT NULL DEFAULT 0,
    min_val TEXT,
    max_val TEXT,
    avg_val REAL,
    is_key_candidate INTEGER NOT NULL DEFAULT 0,
    is_filterable INTEGER NOT NULL DEFAULT 0,
    in_fts INTEGER NOT NULL DEFAULT 0,
    fts_weight REAL NOT NULL DEFAULT 1.0,
    top_values TEXT NOT NULL DEFAULT '[]',
    PRIMARY KEY(table_name, ord)
);
CREATE INDEX IF NOT EXISTS tc_name ON table_columns(table_name, col_name);
CREATE TABLE IF NOT EXISTS table_vocab (
    term TEXT NOT NULL,
    table_name TEXT NOT NULL,
    rows INTEGER NOT NULL,
    PRIMARY KEY(term, table_name)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS table_joins (
    left_table TEXT NOT NULL,
    left_col TEXT NOT NULL,
    right_table TEXT NOT NULL,
    right_col TEXT NOT NULL,
    cardinality TEXT NOT NULL,
    overlap_ratio REAL NOT NULL,
    origin TEXT NOT NULL DEFAULT 'inferred_key',
    PRIMARY KEY(left_table, left_col, right_table, right_col)
);
'''


class _ClosingConnection(sqlite3.Connection):
    def __exit__(self, *args):
        try:
            return super().__exit__(*args)
        finally:
            self.close()


def db_path(index: Path) -> Path:
    return Path(index) / TABLES_DB


def has_tables(index: Path) -> bool:
    return db_path(index).is_file()


def connect_tables(index: Path, write: bool = False):
    path = db_path(index).resolve()
    if not write and not path.is_file():
        return None
    if write:
        db = sqlite3.connect(path, timeout=30, factory=_ClosingConnection)
        try:
            db.execute('PRAGMA journal_mode=WAL')
            db.execute('PRAGMA synchronous=NORMAL')
        except sqlite3.OperationalError:
            pass
        db.executescript(META_SQL)
        cols = {r[1] for r in db.execute('PRAGMA table_info(tables_catalog)')}
        if 'is_snapshot' not in cols:
            db.execute('ALTER TABLE tables_catalog ADD COLUMN is_snapshot INTEGER NOT NULL DEFAULT 0')
        db.execute('PRAGMA cache_size=-48000')
        db.execute('PRAGMA temp_store=FILE')
        db.execute('INSERT OR REPLACE INTO meta VALUES("schema", ?)', (SCHEMA_VERSION,))
        db.commit()
    else:
        db = sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=15, factory=_ClosingConnection)
    db.row_factory = sqlite3.Row
    return db


def tabular_config(raw: dict | None = None) -> dict:
    raw = raw or {}
    return {
        'min_rows': max(1, int(raw.get('min_rows', DEFAULT_MIN_ROWS))),
        'min_bytes': max(1024, int(raw.get('min_bytes', DEFAULT_MIN_BYTES))),
        'force_tabular': list(raw.get('force_tabular', ())),
        'force_prose': list(raw.get('force_prose', ())),
    }


def _glob_match(relative: str, patterns) -> bool:
    name = PurePosixPath(relative).name
    return any(fnmatch.fnmatchcase(relative, p) or fnmatch.fnmatchcase(name, p) for p in patterns)


def _ident(raw: str, fallback: str = 'col') -> str:
    text = unicodedata.normalize('NFKD', str(raw or '')).encode('ascii', 'ignore').decode('ascii')
    text = re.sub(r'[^a-zA-Z0-9]+', '_', text.lower()).strip('_')
    text = re.sub(r'_+', '_', text)
    if not text:
        text = fallback
    if text[0].isdigit():
        text = 'c_' + text
    if text in {'rowid', 'oid', '_rowid_', '_rowid_src'} or text.startswith(('_n_', '_d_')):
        text = 'c_' + text
    return text[:56]


def _unique_idents(headers: list[str]) -> list[str]:
    seen = Counter()
    out = []
    for idx, h in enumerate(headers):
        base = _ident(h, f'col_{idx + 1}')
        seen[base] += 1
        out.append(base if seen[base] == 1 else f'{base}_{seen[base]}')
    return out


def _safe_csv_limit():
    limit = min(sys.maxsize, 16 * 1024 * 1024)
    while limit > 131072:
        try:
            csv.field_size_limit(limit)
            return
        except OverflowError:
            limit //= 2


def _detect_delimiter(path: Path, enc: str, suffix: str) -> str:
    if suffix == '.tsv':
        return '\t'
    with path.open('r', encoding=enc, errors='replace', newline='') as f:
        sample = f.read(32768)
    sample = sample.replace('\x00', '')
    lines = [ln for ln in sample.splitlines() if ln.strip()][:25]
    if not lines:
        return ','
    best_delim, best_score = ',', (-1, -1)
    for delim in (',', ';', '\t', '|'):
        counts = []
        try:
            for row in csv.reader(lines, delimiter=delim):
                if any(c.strip() for c in row):
                    counts.append(len(row))
        except csv.Error:
            continue
        if not counts:
            continue
        mode_cols, mode_freq = Counter(counts).most_common(1)[0]
        if mode_cols < 2:
            continue
        consistency = mode_freq / len(counts)
        if consistency >= 0.6:
            score = (round(consistency, 2), mode_cols)
            if score > best_score:
                best_score = score
                best_delim = delim
    if best_score[0] < 0:
        try:
            dialect = csv.Sniffer().sniff(sample[:8192], delimiters=',;\t|')
            return dialect.delimiter
        except csv.Error:
            return ','
    return best_delim


def _pick_header_index(rows: list[tuple[int, list[str]]]) -> int:
    """Conservatively skip leading multi-row title banners above the real header."""
    if len(rows) < 2:
        return 0
    widths = [sum(1 for c in r if c.strip()) for _, r in rows]
    tail_widths = [w for w in widths[1:] if w >= 2]
    if not tail_widths:
        return 0
    modal_w = Counter(tail_widths).most_common(1)[0][0]
    # Only skip row 0 when row 0 is clearly narrower than the data table below it.
    if widths[0] >= max(2, int(modal_w * 0.6)):
        return 0
    for idx in range(1, min(len(rows), 15)):
        cells = [c.strip() for c in rows[idx][1] if c.strip()]
        if len(cells) < max(2, int(modal_w * 0.6)):
            continue
        if len(set(c.casefold() for c in cells)) < 2:
            continue
        non_num = sum(1 for c in cells if not _REAL_DOT_RE.match(c) and not _REAL_COMMA_RE.match(c))
        if non_num >= len(cells) * 0.5:
            return idx
    return 0


def _peek_csv_info(path: Path, min_rows: int) -> tuple[bool, list[str]]:
    """Fast bounded check: does CSV/TSV have >= min_rows data rows? Also returns normalized headers."""
    try:
        enc = detect_encoding(path)
    except AtlasError:
        return False, []
    delim = _detect_delimiter(path, enc, path.suffix.lower())
    _safe_csv_limit()
    head_rows = []
    data_count = 0
    try:
        with path.open('r', encoding=enc, errors='replace', newline='') as f:
            reader = csv.reader(f, delimiter=delim)
            for idx, row in enumerate(reader, 1):
                if not any(c.strip() for c in row):
                    continue
                if len(head_rows) < 15:
                    head_rows.append((idx, row))
                else:
                    data_count += 1
                    if len(head_rows) + data_count > min_rows + 15:
                        break
    except (OSError, csv.Error):
        return False, []
    if not head_rows:
        return False, []
    h_idx = _pick_header_index(head_rows)
    headers = _unique_idents([c.strip() for c in head_rows[h_idx][1]])
    total_data = (len(head_rows) - h_idx - 1) + data_count
    return total_data >= min_rows, headers


def _peek_xlsx_exceeds(path: Path, min_rows: int) -> bool:
    """Fast bounded check: does any sheet of an XLSX file have >= min_rows non-empty rows?"""
    try:
        with archive(path) as z:
            rels = relationships(z, 'xl/_rels/workbook.xml.rels')
            for sheet in read_xml(z, 'xl/workbook.xml').iter(S + 'sheet'):
                target = rels.get(sheet.get(R + 'id'))
                if not target:
                    continue
                part = target.lstrip('/') if target.startswith('/') else posixpath.normpath('xl/' + target)
                if part not in z.namelist():
                    continue
                rows_seen = 0
                with z.open(part) as stream:
                    for _, elem in ET.iterparse(stream, events=('end',)):
                        if elem.tag == S + 'row':
                            rows_seen += 1
                            elem.clear()
                            if rows_seen > min_rows + 5:
                                return True
    except (AtlasError, OSError, KeyError, ET.ParseError, ValueError, zipfile.BadZipFile):
        return False
    return False


def _peek_xls_exceeds(path: Path, min_rows: int) -> bool:
    """Fast bounded check for legacy `.xls` when optional `xlrd` is installed."""
    try:
        import xlrd
    except ImportError:
        return False
    try:
        book = xlrd.open_workbook(str(path), on_demand=True)
        try:
            for sname in book.sheet_names():
                sh = book.sheet_by_name(sname)
                exceeds = sh.nrows > min_rows + 5
                book.unload_sheet(sname)
                if exceeds:
                    return True
        finally:
            book.release_resources()
    except Exception:
        return False
    return False


def _iter_xls_sheet_rows(book, sheet):
    from .extract import _xls_cell_str
    for ridx in range(sheet.nrows):
        dense = [_xls_cell_str(sheet.cell(ridx, cidx), book.datemode) for cidx in range(sheet.ncols)]
        if any(c.strip() for c in dense):
            yield ridx + 1, dense


def select_tabular(files: list[tuple[Path, str]], config: dict | None = None) -> set[str]:
    """Decide which inventory files route to `tables.sqlite` instead of prose chunking."""
    cfg = tabular_config(config)
    selected = set()
    small_csvs = []  # (path, relative, folder)
    large_headers_by_folder = defaultdict(set)

    for path, relative in files:
        suffix = path.suffix.lower()
        if suffix not in TABULAR_EXTS:
            continue
        if _glob_match(relative, cfg['force_prose']):
            continue
        if _glob_match(relative, cfg['force_tabular']):
            selected.add(relative)
            if suffix in {'.csv', '.tsv'}:
                _, headers = _peek_csv_info(path, 1)
                large_headers_by_folder[posixpath.dirname(relative)].update(headers)
            continue
        try:
            size = path.stat().st_size
        except OSError:
            continue
        if suffix in {'.csv', '.tsv'}:
            exceeds_size = size >= cfg['min_bytes']
            exceeds_rows, headers = _peek_csv_info(path, 1 if exceeds_size else cfg['min_rows'])
            if (exceeds_size or exceeds_rows) and len(headers) >= 2:
                selected.add(relative)
                large_headers_by_folder[posixpath.dirname(relative)].update(headers)
            elif len(headers) >= 2:
                small_csvs.append((relative, posixpath.dirname(relative), set(headers)))
        elif suffix == '.xlsx':
            if size >= cfg['min_bytes'] or _peek_xlsx_exceeds(path, cfg['min_rows']):
                selected.add(relative)
        elif suffix == '.xls':
            try:
                import xlrd  # noqa: F401
                if size >= cfg['min_bytes'] or _peek_xls_exceeds(path, cfg['min_rows']):
                    selected.add(relative)
            except ImportError:
                pass  # Routed to extract.xls so missing-xlrd guidance is reported cleanly.

    # Promote small relational lookup/dimension CSVs sitting alongside a large CSV
    # in the same folder when they share a non-generic key column header.
    for relative, folder, headers in small_csvs:
        shared = (headers & large_headers_by_folder.get(folder, set())) - _GENERIC_JOIN_COLS
        if shared:
            selected.add(relative)
    return selected


# --- Type parsing & inference ------------------------------------------------

def _parse_number(raw: str, allow_comma: bool = False):
    s = raw.strip()
    if not s or _LEADING_ZERO_RE.match(s):
        return None
    if _REAL_DOT_RE.match(s):
        try:
            v = float(s)
            return v if (v == v and abs(v) != float('inf')) else None
        except ValueError:
            return None
    if allow_comma and _REAL_COMMA_RE.match(s):
        try:
            v = float(s.replace(',', '.'))
            return v if (v == v and abs(v) != float('inf')) else None
        except ValueError:
            return None
    return None


def _parse_date(raw: str):
    s = raw.strip()
    if not s or len(s) < 8 or len(s) > 25:
        return None
    m = _ISO_DATE_RE.match(s)
    if m:
        try:
            d = date(int(m[1]), int(m[2]), int(m[3]))
            if 1000 <= d.year <= 2200:
                return f'{d.isoformat()} {m[4]}' if m[4] else d.isoformat()
        except ValueError:
            return None
    m = _DMY_DATE_RE.match(s)
    if m:
        try:
            a, b, y = int(m[1]), int(m[2]), int(m[3])
            day, month = (b, a) if b > 12 >= a else (a, b)
            d = date(y, month, day)
            if 1000 <= d.year <= 2200:
                return d.isoformat()
        except ValueError:
            return None
    return None


def _infer_column_specs(sample_rows: list[list[str]], col_count: int) -> list[dict]:
    specs = []
    for idx in range(col_count):
        vals = [r[idx].strip() for r in sample_rows if idx < len(r) and r[idx].strip()]
        if not vals:
            specs.append({'type': 'text', 'allow_comma': False})
            continue
        if any(_LEADING_ZERO_RE.match(v) for v in vals):
            specs.append({'type': 'text', 'allow_comma': False})
            continue
        n = len(vals)
        int_ok = sum(1 for v in vals if _INT_RE.match(v))
        if int_ok / n >= 0.9:
            specs.append({'type': 'integer', 'allow_comma': False})
            continue
        dot_ok = sum(1 for v in vals if _REAL_DOT_RE.match(v))
        comma_ok = sum(1 for v in vals if _REAL_COMMA_RE.match(v))
        has_dot_decimal = any('.' in v and _REAL_DOT_RE.match(v) for v in vals)
        if dot_ok / n >= 0.9:
            specs.append({'type': 'real', 'allow_comma': False})
            continue
        if not has_dot_decimal and (dot_ok + comma_ok) / n >= 0.9 and comma_ok > 0:
            specs.append({'type': 'real', 'allow_comma': True})
            continue
        date_ok = sum(1 for v in vals if _parse_date(v) is not None)
        if date_ok / n >= 0.9:
            specs.append({'type': 'date_like', 'allow_comma': False})
            continue
        specs.append({'type': 'text', 'allow_comma': False})
    return specs


# --- CSV / TSV stratified sampling & streaming -------------------------------

def _sample_csv(path: Path, enc: str, delim: str, header_row_1based: int) -> list[list[str]]:
    _safe_csv_limit()
    sample = []
    with path.open('r', encoding=enc, errors='replace', newline='') as f:
        reader = csv.reader(f, delimiter=delim)
        for idx, row in enumerate(reader, 1):
            if idx <= header_row_1based or not any(c.strip() for c in row):
                continue
            sample.append(row)
            if len(sample) >= 500:
                break
    size = path.stat().st_size
    if size > 256 * 1024 and enc in {'utf-8', 'utf-8-sig', 'cp1252'}:
        with path.open('rb') as fb:
            for frac in range(1, 9):
                pos = (size * frac) // 9
                fb.seek(pos)
                fb.readline()  # discard partial line
                chunk = fb.read(24576).decode(enc, errors='replace').replace('\x00', '')
                lines = chunk.splitlines()[:-1]
                for row in csv.reader(lines[:60], delimiter=delim):
                    if any(c.strip() for c in row):
                        sample.append(row)
    return sample


def _iter_csv_data(path: Path, enc: str, delim: str, header_row_1based: int):
    _safe_csv_limit()
    with path.open('r', encoding=enc, errors='replace', newline='') as f:
        reader = csv.reader((ln.replace('\x00', '') for ln in f), delimiter=delim)
        for idx, row in enumerate(reader, 1):
            if idx <= header_row_1based:
                continue
            if not any(c.strip() for c in row):
                continue
            yield idx, row


# --- Stdlib XLSX streaming with styles, dates & spilled sharedStrings --------

class _SharedStrings:
    def __init__(self, z):
        self.z = z
        self.mem = None
        self.db = None
        self.tmp_path = None

    def __enter__(self):
        if 'xl/sharedStrings.xml' not in self.z.namelist():
            self.mem = []
            return self
        info = self.z.getinfo('xl/sharedStrings.xml')
        if info.file_size <= SHARED_STRINGS_SPILL_BYTES:
            self.mem = []
            with self.z.open('xl/sharedStrings.xml') as stream:
                for _, elem in ET.iterparse(stream, events=('end',)):
                    if elem.tag == S + 'si':
                        self.mem.append(''.join(t.text or '' for t in elem.iter(S + 't')))
                        elem.clear()
            return self
        fd, name = tempfile.mkstemp(prefix='synapse_ss_', suffix='.sqlite')
        os.close(fd)
        self.tmp_path = Path(name)
        self.db = sqlite3.connect(str(self.tmp_path))
        self.db.execute('PRAGMA synchronous=OFF')
        self.db.execute('PRAGMA journal_mode=OFF')
        self.db.execute('CREATE TABLE ss(idx INTEGER PRIMARY KEY, val TEXT NOT NULL)')
        batch, idx = [], 0
        with self.z.open('xl/sharedStrings.xml') as stream:
            for _, elem in ET.iterparse(stream, events=('end',)):
                if elem.tag == S + 'si':
                    batch.append((idx, ''.join(t.text or '' for t in elem.iter(S + 't'))))
                    idx += 1
                    elem.clear()
                    if len(batch) >= 5000:
                        self.db.executemany('INSERT INTO ss VALUES(?,?)', batch)
                        batch.clear()
        if batch:
            self.db.executemany('INSERT INTO ss VALUES(?,?)', batch)
        self.db.commit()
        return self

    def get(self, idx: int) -> str:
        if self.mem is not None:
            return self.mem[idx] if 0 <= idx < len(self.mem) else ''
        row = self.db.execute('SELECT val FROM ss WHERE idx=?', (idx,)).fetchone()
        return row[0] if row else ''

    def __exit__(self, *args):
        if self.db is not None:
            self.db.close()
        if self.tmp_path is not None and self.tmp_path.exists():
            try:
                self.tmp_path.unlink()
            except OSError:
                pass


def _is_date_format_code(code: str) -> bool:
    cleaned = re.sub(r'"[^"]*"', '', code or '')
    cleaned = re.sub(r'\[[^\]]*\]', '', cleaned)
    if not cleaned:
        return False
    low = cleaned.casefold()
    if '[h]' in (code or '').casefold() or '[m]' in (code or '').casefold():
        return False
    return bool(re.search(r'(?:yy|dd|mmm|mm[-/]|[-/]mm)', low))


def _xlsx_date_style_ids(z) -> set[int]:
    if 'xl/styles.xml' not in z.namelist():
        return set()
    root = read_xml(z, 'xl/styles.xml')
    custom_dates = set()
    for nf in root.findall('.//' + S + 'numFmts/' + S + 'numFmt'):
        fid = nf.get('numFmtId')
        code = nf.get('formatCode', '')
        if fid and fid.isdigit() and _is_date_format_code(code):
            custom_dates.add(int(fid))
    date_xfs = set()
    cell_xfs = root.find(S + 'cellXfs')
    if cell_xfs is not None:
        for idx, xf in enumerate(cell_xfs.findall(S + 'xf')):
            fid = xf.get('numFmtId')
            if fid and fid.isdigit():
                n = int(fid)
                if n in _EXCEL_DATE_FMT_IDS or n in custom_dates:
                    date_xfs.add(idx)
    return date_xfs


def _xlsx_serial_to_iso(raw: str, date1904: bool) -> str:
    try:
        serial = float(raw)
    except ValueError:
        return raw
    if serial < 0 or serial > 2958465:
        return raw
    days = int(serial)
    frac = serial - days
    if date1904:
        base = datetime(1904, 1, 1) + timedelta(days=days)
    else:
        # Excel erroneously treats 1900 as a leap year (serial 60 = 1900-02-29).
        epoch = datetime(1899, 12, 30) if days >= 60 else datetime(1899, 12, 31)
        base = epoch + timedelta(days=days)
    if frac > 1e-6:
        secs = int(round(frac * 86400))
        base = base + timedelta(seconds=secs)
        return base.strftime('%Y-%m-%d %H:%M:%S')
    return base.strftime('%Y-%m-%d')


def _col_index(ref: str, fallback: int) -> int:
    m = _CELL_REF_RE.match(ref or '')
    if not m:
        return fallback
    idx = 0
    for ch in m[1].upper():
        idx = idx * 26 + (ord(ch) - ord('A') + 1)
    return idx - 1


def _iter_xlsx_sheet_rows(z, part: str, ss: _SharedStrings, date_xfs: set[int], date1904: bool):
    with z.open(part) as stream:
        for _, row in ET.iterparse(stream, events=('end',)):
            if row.tag != S + 'row':
                continue
            rnum = int(row.get('r') or '0')
            sparse = {}
            max_col = -1
            next_col = 0
            for cell in row.findall(S + 'c'):
                cidx = _col_index(cell.get('r', ''), next_col)
                next_col = cidx + 1
                kind = cell.get('t', '')
                style = cell.get('s', '')
                val = cell.findtext(S + 'v', '')
                if kind == 's' and val:
                    val = ss.get(int(val))
                elif kind == 'inlineStr':
                    val = ''.join(t.text or '' for t in cell.iter(S + 't'))
                elif kind == 'b':
                    val = 'TRUE' if val == '1' else 'FALSE' if val == '0' else val
                elif kind == '' and val and style.isdigit() and int(style) in date_xfs:
                    val = _xlsx_serial_to_iso(val, date1904)
                val = (val or '').replace('\x00', '')
                if val != '':
                    sparse[cidx] = val
                    if cidx > max_col:
                        max_col = cidx
            row.clear()
            if sparse:
                dense = [sparse.get(i, '') for i in range(max_col + 1)]
                yield rnum, dense


# --- Core table ingestion into `_atlas/tables.sqlite` ------------------------

def _fold(term: str) -> str:
    """A query word as the FTS5 tokenizer stores it (`unicode61 remove_diacritics 2`)."""
    return ''.join(c for c in unicodedata.normalize('NFKD', term.lower()) if not unicodedata.combining(c))


def _probe_columns(fts_cols: list[dict]) -> tuple[list[str], str]:
    """Columns the consult probe matches: high-signal key/title/category columns when the table has others too."""
    hi_cols = [c['col_name'] for c in fts_cols if c['fts_weight'] >= 4.0]
    if hi_cols and len(hi_cols) < len(fts_cols):
        return hi_cols, '{' + ' '.join(hi_cols) + '} : '
    return [c['col_name'] for c in fts_cols], ''


def _index_vocab(tdb, table_name: str, fts_table: str | None, probe_cols: list[str]):
    """Record which terms the probe columns of one table hold, and in how many rows (summed over columns)."""
    tdb.execute('DELETE FROM table_vocab WHERE table_name=?', (table_name,))
    if not fts_table or not probe_cols:
        return
    tdb.execute('DROP TABLE IF EXISTS temp.atlas_vocab')
    tdb.execute(f'CREATE VIRTUAL TABLE temp.atlas_vocab USING fts5vocab(main, "{fts_table}", "col")')
    try:
        slots = ','.join('?' for _ in probe_cols)
        tdb.execute(f'INSERT INTO table_vocab SELECT term, ?, sum(doc) FROM temp.atlas_vocab '
                    f'WHERE col IN ({slots}) GROUP BY term', [table_name, *probe_cols])
    finally:
        tdb.execute('DROP TABLE temp.atlas_vocab')


def ensure_vocab(index: Path) -> bool:
    """Build `table_vocab` for an index made before it existed (or by another VOCAB_VERSION). True when rebuilt."""
    if not has_tables(index):
        return False
    with connect_tables(index, write=True) as tdb:
        row = tdb.execute("SELECT value FROM meta WHERE key='vocab_version'").fetchone()
        if row and row[0] == VOCAB_VERSION:
            return False
        tdb.execute('BEGIN IMMEDIATE')
        tdb.execute('DELETE FROM table_vocab')
        for tm in tdb.execute('SELECT name, fts_table FROM tables_catalog WHERE fts_table IS NOT NULL').fetchall():
            fts_cols = [c for c in _table_columns(tdb, tm['name']) if c['in_fts']]
            _index_vocab(tdb, tm['name'], tm['fts_table'], _probe_columns(fts_cols)[0])
        tdb.execute("INSERT OR REPLACE INTO meta VALUES('vocab_version', ?)", (VOCAB_VERSION,))
        tdb.commit()
    return True


def sync_snapshot_flags(index: Path, folders=SNAPSHOT_FOLDERS) -> int:
    """Update `tables_catalog.is_snapshot` in place for all indexed tables."""
    if not has_tables(index):
        return 0
    with connect_tables(index, write=True) as tdb:
        tdb.execute('BEGIN IMMEDIATE')
        updated = 0
        for r in tdb.execute('SELECT name, source_path, is_snapshot FROM tables_catalog').fetchall():
            flag = 1 if in_snapshot_folder(r['source_path'], folders) else 0
            if r['is_snapshot'] != flag:
                tdb.execute('UPDATE tables_catalog SET is_snapshot=? WHERE name=?', (flag, r['name']))
                updated += 1
        tdb.commit()
        return updated


def _read_snapshot_folders(index: Path):
    atlas_db = Path(index) / 'atlas.sqlite'
    if not atlas_db.is_file():
        return SNAPSHOT_FOLDERS
    try:
        from .index import connect, snapshot_folders
        with connect(index) as db:
            return snapshot_folders(db)
    except (AtlasError, sqlite3.Error, OSError):
        return SNAPSHOT_FOLDERS


class _TermIndex:
    """Which candidate tables can match the query, read from `table_vocab` in one pass."""

    def __init__(self, tdb, tokens):
        self.folded = {t: _fold(t) for t in tokens}
        terms = sorted(set(self.folded.values()))
        self.rows = defaultdict(dict)
        for term, table, rows in tdb.execute(
                f'SELECT term, table_name, rows FROM table_vocab WHERE term IN ({",".join("?" for _ in terms)})', terms):
            self.rows[table][term] = rows
        # Prefix forms exactly as `_fts_expr(prefix=True)` writes them.
        self.prefixed = {}
        for t in tokens:
            if len(t) >= 4 and t.isascii() and t.isalpha():
                stem = stem_prefix(t)
                self.prefixed[t] = {r[0] for r in tdb.execute(
                    'SELECT DISTINCT table_name FROM table_vocab WHERE term >= ? AND term < ?', (stem, stem + '\U0010ffff'))}

    def count(self, table, token):
        return self.rows.get(table, {}).get(self.folded[token], 0)

    def may_match(self, table, tokens, prefix):
        return all(self.count(table, t) or (prefix and table in self.prefixed.get(t, ())) for t in tokens)


def _ready_vocab(tdb):
    row = tdb.execute("SELECT value FROM meta WHERE key='vocab_version'").fetchone()
    return bool(row and row[0] == VOCAB_VERSION)


def _collection_generic(index: Path, tokens) -> set:
    """Query words so frequent in the prose of this collection (over 1% of passages, at least 50)
    that they are its everyday vocabulary, not evidence that a table answers the question."""
    if not tokens:
        return set()
    from .index import connect, meta
    found = set()
    with connect(index) as db:
        total = meta(db, 'passages')
        total = int(total) if total is not None else db.execute('SELECT count(*) FROM search_docsize').fetchone()[0]
        limit = max(50, total // 100)
        for t in tokens:
            seen = db.execute('SELECT count(*) FROM (SELECT 1 FROM search WHERE search MATCH ? LIMIT ?)',
                              ('"' + t.replace('"', '""') + '"', limit + 1)).fetchone()[0]
            if seen > limit:
                found.add(t)
    return found


def _drop_table_artifacts(tdb, name: str):
    row = tdb.execute('SELECT data_table, fts_table FROM tables_catalog WHERE name=?', (name,)).fetchone()
    if row:
        if row['fts_table']:
            tdb.execute(f'DROP TABLE IF EXISTS "{row["fts_table"]}"')
        tdb.execute(f'DROP TABLE IF EXISTS "{row["data_table"]}"')
        tdb.execute('DELETE FROM table_columns WHERE table_name=?', (name,))
        tdb.execute('DELETE FROM table_vocab WHERE table_name=?', (name,))
        tdb.execute('DELETE FROM table_joins WHERE left_table=? OR right_table=?', (name, name))
        tdb.execute('DELETE FROM tables_catalog WHERE name=?', (name,))


def remove_source_tables(index: Path, source_path: str):
    if not has_tables(index):
        return 0
    with connect_tables(index, write=True) as tdb:
        rows = tdb.execute('SELECT name FROM tables_catalog WHERE source_path=?', (source_path,)).fetchall()
        if not rows:
            return 0
        tdb.execute('BEGIN IMMEDIATE')
        for r in rows:
            _drop_table_artifacts(tdb, r['name'])
        tdb.commit()
        return len(rows)


def compact_tables(index: Path, *, did_delete: bool = False, force: bool = False) -> dict:
    """Reclaim SQLite freelist pages in `_atlas/tables.sqlite` when dead space is significant."""
    if not has_tables(index):
        return {'optimized': False, 'vacuumed': False, 'dead_bytes_before': 0}
    from .index import compact_sqlite
    with connect_tables(index, write=True) as tdb:
        return compact_sqlite(tdb, fts_tables=(), did_delete=did_delete, force=force)


def _table_name_for(tdb, source_path: str, sheet: str = '') -> str:
    p = PurePosixPath(source_path)
    base = _ident(p.stem, 'table')
    if sheet:
        base = _ident(f'{p.stem}__{sheet}', base)
    existing = tdb.execute('SELECT source_path, sheet FROM tables_catalog WHERE name=?', (base,)).fetchone()
    if existing is None or (existing['source_path'] == source_path and existing['sheet'] == sheet):
        return base
    parent = _ident(p.parent.as_posix().replace('/', '_'), 'dir')
    cand = _ident(f'{parent}__{base}', base)
    idx = 2
    while True:
        existing = tdb.execute('SELECT source_path, sheet FROM tables_catalog WHERE name=?', (cand,)).fetchone()
        if existing is None or (existing['source_path'] == source_path and existing['sheet'] == sheet):
            return cand
        cand = f'{base}_{idx}'
        idx += 1


def _ingest_stream(tdb, table_name: str, source_path: str, source_sha: str, sheet: str,
                   raw_headers: list[str], header_row: int, delimiter: str, enc: str,
                   sample_rows: list[list[str]], row_iter, warnings: list[str]):
    col_count = max(len(raw_headers), max((len(r) for r in sample_rows), default=0))
    headers = [raw_headers[i].strip() if i < len(raw_headers) and raw_headers[i].strip() else f'col_{i + 1}'
               for i in range(col_count)]
    col_names = _unique_idents(headers)
    specs = _infer_column_specs(sample_rows, col_count)

    data_table = 't_' + table_name
    fts_table = 'f_' + table_name
    _drop_table_artifacts(tdb, table_name)

    col_defs = ['_rowid_src INTEGER NOT NULL']
    insert_cols = ['_rowid_src']
    shadow_map = {}  # col_idx -> (shadow_col_name, kind, allow_comma)
    for idx, (cname, spec) in enumerate(zip(col_names, specs)):
        col_defs.append(f'"{cname}" TEXT NOT NULL DEFAULT ""')
        insert_cols.append(f'"{cname}"')
        if spec['type'] in ('integer', 'real'):
            sname = '_n_' + cname
            col_defs.append(f'"{sname}" REAL')
            insert_cols.append(f'"{sname}"')
            shadow_map[idx] = (sname, spec['type'], spec['allow_comma'])
        elif spec['type'] == 'date_like':
            sname = '_d_' + cname
            col_defs.append(f'"{sname}" TEXT')
            insert_cols.append(f'"{sname}"')
            shadow_map[idx] = (sname, 'date_like', False)

    tdb.execute(f'CREATE TABLE "{data_table}" ({", ".join(col_defs)})')
    placeholders = ','.join('?' for _ in insert_cols)
    insert_sql = f'INSERT INTO "{data_table}" ({",".join(insert_cols)}) VALUES ({placeholders})'

    # Per-column streaming accumulators
    null_counts = [0] * col_count
    non_num_counts = [0] * col_count
    num_mins = [None] * col_count
    num_maxs = [None] * col_count
    num_sums = [0.0] * col_count
    num_valid = [0] * col_count
    date_mins = [None] * col_count
    date_maxs = [None] * col_count
    len_sums = [0] * col_count
    non_empty = [0] * col_count
    multiword = [0] * col_count
    url_like = [0] * col_count
    distinct_trackers = [Counter() for _ in range(col_count)]
    distinct_overflow = [False] * col_count

    batch = []
    row_count = 0
    ragged_extra = 0

    for rnum, row in row_iter:
        if len(row) > col_count:
            ragged_extra += 1
        vals = [rnum]
        for idx in range(col_count):
            raw = row[idx] if idx < len(row) else ''
            s = raw.strip()
            vals.append(raw)
            if not s:
                null_counts[idx] += 1
                if idx in shadow_map:
                    vals.append(None)
                continue
            non_empty[idx] += 1
            len_sums[idx] += len(s)
            if ' ' in s:
                multiword[idx] += 1
            elif s.startswith(('http://', 'https://')):
                url_like[idx] += 1
            if not distinct_overflow[idx]:
                tr = distinct_trackers[idx]
                if s in tr or len(tr) < MAX_FILTER_DISTINCT:
                    tr[s] += 1
                else:
                    distinct_overflow[idx] = True
                    tr.clear()
            if idx in shadow_map:
                _, kind, allow_comma = shadow_map[idx]
                if kind in ('integer', 'real'):
                    parsed = _parse_number(s, allow_comma)
                    vals.append(parsed)
                    if parsed is None:
                        non_num_counts[idx] += 1
                    else:
                        num_valid[idx] += 1
                        num_sums[idx] += parsed
                        if num_mins[idx] is None or parsed < num_mins[idx]:
                            num_mins[idx] = parsed
                        if num_maxs[idx] is None or parsed > num_maxs[idx]:
                            num_maxs[idx] = parsed
                else:
                    parsed = _parse_date(s)
                    vals.append(parsed)
                    if parsed is None:
                        non_num_counts[idx] += 1
                    else:
                        if date_mins[idx] is None or parsed < date_mins[idx]:
                            date_mins[idx] = parsed
                        if date_maxs[idx] is None or parsed > date_maxs[idx]:
                            date_maxs[idx] = parsed
        batch.append(tuple(vals))
        row_count += 1
        if len(batch) >= BATCH_SIZE:
            tdb.executemany(insert_sql, batch)
            batch.clear()
    if batch:
        tdb.executemany(insert_sql, batch)
        batch.clear()

    if ragged_extra:
        warnings.append(f'{ragged_extra} row(s) had extra cells beyond header width ({col_count}); extra cells ignored.')

    # Compute exact distinct counts for candidate key columns & create targeted B-tree indexes
    key_candidates = []
    filter_cols = []
    col_records = []
    indexed_shadows = 0

    for idx in range(col_count):
        cname = col_names[idx]
        spec = specs[idx]
        ne = non_empty[idx]
        avg_len = (len_sums[idx] / ne) if ne else 0.0
        mw_ratio = (multiword[idx] / ne) if ne else 0.0
        is_key = 0
        is_filterable = 0
        top_vals = []

        if not distinct_overflow[idx]:
            dcount = len(distinct_trackers[idx])
            if 1 <= dcount <= MAX_FILTER_DISTINCT:
                is_filterable = 1
                top_vals = [[v, c] for v, c in distinct_trackers[idx].most_common(20)]
            if row_count > 0 and ne == row_count and dcount == row_count and avg_len <= 64 and mw_ratio < 0.05:
                is_key = 1
        else:
            # Overflowed 500 distinct values: check uniqueness ONLY if plausible key/identifier column
            plausible_key = (
                ne >= max(1, int(row_count * 0.95))
                and avg_len <= 64
                and mw_ratio < 0.05
                and spec['type'] in ('text', 'integer')
            )
            if plausible_key:
                tdb.execute(f'CREATE INDEX "idx_{table_name}_{cname}_raw" ON "{data_table}"("{cname}")')
                dcount = tdb.execute(f'SELECT COUNT(DISTINCT "{cname}") FROM "{data_table}" WHERE "{cname}" <> ""').fetchone()[0]
                if ne == row_count and dcount == row_count:
                    is_key = 1
            else:
                dcount = MAX_FILTER_DISTINCT + 1  # > 500 sentinel (avoids full scan on long descriptions)

        if is_key:
            key_candidates.append(cname)
        elif is_filterable and dcount >= 2:
            filter_cols.append((dcount, cname))

        if spec['type'] in ('integer', 'real'):
            min_v = str(num_mins[idx]) if num_mins[idx] is not None else None
            max_v = str(num_maxs[idx]) if num_maxs[idx] is not None else None
            avg_v = round(num_sums[idx] / num_valid[idx], 6) if num_valid[idx] else None
        elif spec['type'] == 'date_like':
            min_v = date_mins[idx]
            max_v = date_maxs[idx]
            avg_v = None
        else:
            min_v = max_v = avg_v = None

        col_records.append({
            'ord': idx, 'col_name': cname, 'original_name': headers[idx],
            'inferred_type': spec['type'], 'has_shadow': int(idx in shadow_map),
            'distinct_count': dcount, 'null_count': null_counts[idx],
            'non_numeric_rows': non_num_counts[idx],
            'min_val': min_v, 'max_val': max_v, 'avg_val': avg_v,
            'is_key_candidate': is_key, 'is_filterable': is_filterable,
            'avg_len': avg_len, 'mw_ratio': mw_ratio,
            'url_ratio': (url_like[idx] / ne) if ne else 0.0,
            'top_values': top_vals,
        })

    # Ensure B-tree indexes on keys, high-distinct joinable codes, top filterable columns, and shadow numerics
    primary_key = key_candidates[0] if key_candidates else None
    indexed_cols = set()
    for rec in col_records:
        cname = rec['col_name']
        if rec['is_key_candidate']:
            tdb.execute(f'CREATE INDEX IF NOT EXISTS "idx_{table_name}_{cname}_raw" ON "{data_table}"("{cname}")')
            tdb.execute(f'CREATE INDEX IF NOT EXISTS "idx_{table_name}_{cname}_nc" ON "{data_table}"(trim("{cname}") COLLATE NOCASE)')
            indexed_cols.add(cname)
        elif rec['distinct_count'] > MAX_FILTER_DISTINCT and rec['avg_len'] <= 48 and rec['mw_ratio'] < 0.05 and rec['inferred_type'] in ('text', 'integer'):
            # High-cardinality join/foreign key column (e.g. sku in 1.2M prices table)
            tdb.execute(f'CREATE INDEX IF NOT EXISTS "idx_{table_name}_{cname}_raw" ON "{data_table}"("{cname}")')
            indexed_cols.add(cname)

    # Index up to 8 most useful categorical filter columns (composite with join key if one exists!)
    join_partner_col = primary_key or next(
        (r['col_name'] for r in col_records if r['col_name'] in indexed_cols and not r['is_filterable']),
        None,
    )
    filter_cols.sort(key=lambda x: x[0])
    for _, cname in filter_cols[:8]:
        if cname in indexed_cols:
            continue
        if join_partner_col and join_partner_col != cname:
            tdb.execute(
                f'CREATE INDEX IF NOT EXISTS "idx_{table_name}_{cname}_flt" '
                f'ON "{data_table}"(trim("{cname}") COLLATE NOCASE, "{join_partner_col}")'
            )
        else:
            tdb.execute(
                f'CREATE INDEX IF NOT EXISTS "idx_{table_name}_{cname}_flt" '
                f'ON "{data_table}"(trim("{cname}") COLLATE NOCASE)'
            )
        indexed_cols.add(cname)

    for rec in col_records:
        if rec['has_shadow'] and indexed_shadows < 3:
            # Skip redundant shadow B-tree index on integer columns already indexed as keys/filters
            if rec['inferred_type'] == 'integer' and rec['col_name'] in indexed_cols:
                continue
            sname = ('_d_' if rec['inferred_type'] == 'date_like' else '_n_') + rec['col_name']
            tdb.execute(f'CREATE INDEX IF NOT EXISTS "idx_{table_name}_{sname}" ON "{data_table}"("{sname}")')
            indexed_shadows += 1

    # Decide FTS5 columns (external-content FTS5 avoids duplicating raw text bytes).
    # Huge fact tables (>200k rows) only build FTS5 if they have high-diversity multi-word prose.
    has_descriptive_text = any(
        r['inferred_type'] == 'text' and r['distinct_count'] > MAX_FILTER_DISTINCT
        and r['mw_ratio'] >= 0.15 and r['url_ratio'] < 0.8
        for r in col_records
    )
    build_fts = (row_count <= 200_000) or has_descriptive_text
    fts_cols = []
    if build_fts and row_count > 0:
        for rec in col_records:
            if rec['distinct_count'] <= 1 or rec['url_ratio'] >= 0.8:
                continue
            if rec['inferred_type'] == 'text' or (rec['is_key_candidate'] and row_count <= 200_000):
                rec['in_fts'] = 1
                if rec['is_key_candidate']:
                    rec['fts_weight'] = 6.0
                elif rec['avg_len'] <= 80:
                    rec['fts_weight'] = 4.0
                else:
                    rec['fts_weight'] = 1.0
                fts_cols.append(rec['col_name'])

    actual_fts = None
    if fts_cols:
        col_list = ', '.join(f'"{c}"' for c in fts_cols)
        tdb.execute(
            f'CREATE VIRTUAL TABLE "{fts_table}" USING fts5('
            f'{col_list}, content="{data_table}", content_rowid="rowid", '
            f"tokenize='unicode61 remove_diacritics 2')"
        )
        tdb.execute(f'INSERT INTO "{fts_table}"("{fts_table}") VALUES("rebuild")')
        actual_fts = fts_table

    built_at = time.strftime('%Y-%m-%dT%H:%M:%S%z')
    is_snap = 1 if in_snapshot_folder(source_path, SNAPSHOT_FOLDERS) else 0
    tdb.execute(
        'INSERT INTO tables_catalog('
        'name, data_table, fts_table, source_path, source_sha, sheet, '
        'row_count, col_count, header_row, delimiter, encoding, '
        'primary_key_cols, warnings, built_at, is_snapshot'
        ') VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
        (table_name, data_table, actual_fts, source_path, source_sha, sheet,
         row_count, col_count, header_row, delimiter, enc,
         json_text(key_candidates), json_text(warnings), built_at, is_snap),
    )
    tdb.executemany(
        'INSERT INTO table_columns VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
        [(table_name, r['ord'], r['col_name'], r['original_name'], r['inferred_type'],
          r['has_shadow'], r['distinct_count'], r['null_count'], r['non_numeric_rows'],
          r['min_val'], r['max_val'], r['avg_val'], r['is_key_candidate'],
          r['is_filterable'], r.get('in_fts', 0), r.get('fts_weight', 1.0),
          json_text(r['top_values'])) for r in col_records],
    )
    probe_cols = _probe_columns([{'col_name': r['col_name'], 'fts_weight': r.get('fts_weight', 1.0)}
                                 for r in col_records if r.get('in_fts')])[0]
    _index_vocab(tdb, table_name, actual_fts, probe_cols)
    return {'name': table_name, 'rows': row_count, 'cols': col_count, 'warnings': warnings}


def ingest_source(index: Path, path: Path, source_path: str, source_sha: str,
                  warnings: list[str], config: dict | None = None) -> list[dict]:
    """Ingest one CSV, TSV or XLSX file into `_atlas/tables.sqlite`."""
    suffix = path.suffix.lower()
    cfg = tabular_config(config)
    results = []
    with connect_tables(index, write=True) as tdb:
        tdb.execute('BEGIN IMMEDIATE')
        # Remove any stale tables previously produced by this source path
        for old in tdb.execute('SELECT name FROM tables_catalog WHERE source_path=?', (source_path,)).fetchall():
            _drop_table_artifacts(tdb, old['name'])
        if suffix in {'.csv', '.tsv'}:
            enc = detect_encoding(path)
            if enc == 'cp1252':
                warnings.append('Fallback Windows-1252 decoding; verify special characters in source.')
            delim = _detect_delimiter(path, enc, suffix)
            _safe_csv_limit()
            head_rows = []
            with path.open('r', encoding=enc, errors='replace', newline='') as f:
                reader = csv.reader((ln.replace('\x00', '') for ln in f), delimiter=delim)
                for idx, row in enumerate(reader, 1):
                    if any(c.strip() for c in row):
                        head_rows.append((idx, row))
                        if len(head_rows) >= 15:
                            break
            if not head_rows:
                tdb.commit()
                return []
            h_idx = _pick_header_index(head_rows)
            header_row, raw_headers = head_rows[h_idx]
            if h_idx > 0:
                warnings.append(f'Skipped {h_idx} title/banner row(s) before header row {header_row}.')
            sample = _sample_csv(path, enc, delim, header_row)
            tname = _table_name_for(tdb, source_path)
            res = _ingest_stream(
                tdb, tname, source_path, source_sha, '', raw_headers, header_row,
                delim, enc, sample, _iter_csv_data(path, enc, delim, header_row), list(warnings),
            )
            results.append(res)
        elif suffix == '.xlsx':
            with archive(path) as z:
                wb = read_xml(z, 'xl/workbook.xml')
                wb_pr = wb.find(S + 'workbookPr')
                date1904 = bool(wb_pr is not None and wb_pr.get('date1904') in ('1', 'true', 'True'))
                rels = relationships(z, 'xl/_rels/workbook.xml.rels')
                date_xfs = _xlsx_date_style_ids(z)
                sheets = list(wb.iter(S + 'sheet'))
                multi_sheet = len(sheets) > 1
                with _SharedStrings(z) as ss:
                    for sheet in sheets:
                        sname = sheet.get('name', 'Sheet')
                        target = rels.get(sheet.get(R + 'id'))
                        if not target:
                            continue
                        part = target.lstrip('/') if target.startswith('/') else posixpath.normpath('xl/' + target)
                        if part not in z.namelist():
                            continue
                        # Pass 1: header & sample (bounded to first 1000 non-empty rows)
                        head_rows, sample = [], []
                        for rnum, dense in _iter_xlsx_sheet_rows(z, part, ss, date_xfs, date1904):
                            if len(head_rows) < 15:
                                head_rows.append((rnum, dense))
                            else:
                                sample.append(dense)
                                if len(sample) >= 1000:
                                    break
                        if not head_rows:
                            continue
                        h_idx = _pick_header_index(head_rows)
                        header_row, raw_headers = head_rows[h_idx]
                        sheet_warnings = list(warnings)
                        if h_idx > 0:
                            sheet_warnings.append(f'Sheet "{sname}": skipped {h_idx} title/banner row(s) before header row {header_row}.')
                        full_sample = [r for _, r in head_rows[h_idx + 1:]] + sample
                        tname = _table_name_for(tdb, source_path, sname if multi_sheet else '')

                        def _sheet_data(p=part, hrow=header_row):
                            for rn, d in _iter_xlsx_sheet_rows(z, p, ss, date_xfs, date1904):
                                if rn > hrow:
                                    yield rn, d

                        res = _ingest_stream(
                            tdb, tname, source_path, source_sha, sname, raw_headers, header_row,
                            '', 'xlsx', full_sample, _sheet_data(), sheet_warnings,
                        )
                        results.append(res)
        elif suffix == '.xls':
            try:
                import xlrd
            except ImportError:
                raise AtlasError('Estrattore XLS assente. Installare: python -m pip install "xlrd==2.0.1"')
            book = xlrd.open_workbook(str(path), on_demand=True)
            try:
                snames = book.sheet_names()
                multi_sheet = len(snames) > 1
                for sname in snames:
                    sheet = book.sheet_by_name(sname)
                    head_rows, sample = [], []
                    for rnum, dense in _iter_xls_sheet_rows(book, sheet):
                        if len(head_rows) < 15:
                            head_rows.append((rnum, dense))
                        else:
                            sample.append(dense)
                            if len(sample) >= 1000:
                                break
                    if not head_rows:
                        book.unload_sheet(sname)
                        continue
                    h_idx = _pick_header_index(head_rows)
                    header_row, raw_headers = head_rows[h_idx]
                    sheet_warnings = list(warnings)
                    if h_idx > 0:
                        sheet_warnings.append(f'Sheet "{sname}": skipped {h_idx} title/banner row(s) before header row {header_row}.')
                    full_sample = [r for _, r in head_rows[h_idx + 1:]] + sample
                    tname = _table_name_for(tdb, source_path, sname if multi_sheet else '')

                    def _xls_data(b=book, sh=sheet, hrow=header_row):
                        for rn, d in _iter_xls_sheet_rows(b, sh):
                            if rn > hrow:
                                yield rn, d

                    res = _ingest_stream(
                        tdb, tname, source_path, source_sha, sname, raw_headers, header_row,
                        '', 'xls', full_sample, _xls_data(), sheet_warnings,
                    )
                    results.append(res)
                    book.unload_sheet(sname)
            finally:
                book.release_resources()
        else:
            raise AtlasError('Unsupported tabular extension: ' + suffix)
        tdb.commit()
    return results


def detect_joins(index: Path) -> int:
    """Detect candidate inter-table join keys (`origin = inferred_key`) via bounded overlap."""
    if not has_tables(index):
        return 0
    with connect_tables(index, write=True) as tdb:
        tables = {r['name']: dict(r) for r in tdb.execute('SELECT * FROM tables_catalog ORDER BY name')}
        if len(tables) < 2:
            tdb.execute('DELETE FROM table_joins')
            tdb.commit()
            return 0
        cols_by_table = defaultdict(dict)
        for c in tdb.execute('SELECT * FROM table_columns ORDER BY table_name, ord'):
            cols_by_table[c['table_name']][c['col_name']] = dict(c)

        found = []
        names = sorted(tables)
        for i, left in enumerate(names):
            for right in names[i + 1:]:
                lcols = cols_by_table[left]
                rcols = cols_by_table[right]
                shared = sorted((set(lcols) & set(rcols)) - _GENERIC_JOIN_COLS)
                for col in shared:
                    lc, rc = lcols[col], rcols[col]
                    if lc['inferred_type'] == 'real' or rc['inferred_type'] == 'real':
                        continue
                    if lc['distinct_count'] < 2 or rc['distinct_count'] < 2:
                        continue
                    if not (lc['is_key_candidate'] or rc['is_key_candidate']):
                        # Still allow code-like columns with identical name when neither is long prose
                        if lc['inferred_type'] == 'date_like' or rc['inferred_type'] == 'date_like':
                            continue
                        if lc['distinct_count'] <= 5 and rc['distinct_count'] <= 5:
                            continue
                    # Sample up to 300 distinct non-empty values from the smaller table
                    lt, rt = tables[left], tables[right]
                    small_t, small_dt, big_dt = (left, lt['data_table'], rt['data_table']) if lt['row_count'] <= rt['row_count'] else (right, rt['data_table'], lt['data_table'])
                    sample_vals = [
                        r[0] for r in tdb.execute(
                            f'SELECT DISTINCT "{col}" FROM "{small_dt}" WHERE "{col}" <> "" LIMIT 300'
                        )
                    ]
                    if not sample_vals:
                        continue
                    slots = ','.join('?' for _ in sample_vals)
                    matched = tdb.execute(
                        f'SELECT COUNT(DISTINCT "{col}") FROM "{big_dt}" WHERE "{col}" IN ({slots})',
                        sample_vals,
                    ).fetchone()[0]
                    ratio = round(matched / len(sample_vals), 3)
                    min_ratio = 0.5 if len(sample_vals) < 5 else 0.2
                    if matched == 0 or ratio < min_ratio:
                        continue
                    lu = bool(lc['is_key_candidate'])
                    ru = bool(rc['is_key_candidate'])
                    if lu and ru:
                        card_lr, card_rl = 'one_to_one', 'one_to_one'
                    elif lu and not ru:
                        card_lr, card_rl = 'one_to_many', 'many_to_one'
                    elif not lu and ru:
                        card_lr, card_rl = 'many_to_one', 'one_to_many'
                    else:
                        card_lr, card_rl = 'many_to_many', 'many_to_many'
                    found.append((left, col, right, col, card_lr, ratio, 'inferred_key'))
                    found.append((right, col, left, col, card_rl, ratio, 'inferred_key'))

        tdb.execute('BEGIN IMMEDIATE')
        tdb.execute('DELETE FROM table_joins')
        tdb.executemany('INSERT OR REPLACE INTO table_joins VALUES(?,?,?,?,?,?,?)', found)
        tdb.commit()
        return len(found) // 2


# --- Visibility helper (ready for Phase 2 roles) -----------------------------

def _allowed(source_path: str, allowed_paths, table_name: str = '') -> bool:
    if allowed_paths is None:
        return True
    if hasattr(allowed_paths, 'allows_table'):
        return bool(allowed_paths.allows_table(table_name, source_path))
    if callable(allowed_paths):
        return bool(allowed_paths(source_path))
    return source_path in allowed_paths


def _get_table(tdb, name: str, allowed_paths=None) -> dict:
    row = tdb.execute('SELECT * FROM tables_catalog WHERE name=?', (name,)).fetchone()
    if row is None:
        row = tdb.execute('SELECT * FROM tables_catalog WHERE lower(name)=?', (name.lower(),)).fetchone()
    if row is None or not _allowed(row['source_path'], allowed_paths, row['name']):
        raise AtlasError('Not found: ' + name)
    return dict(row)


def _table_columns(tdb, table_name: str) -> list[dict]:
    return [dict(r) for r in tdb.execute('SELECT * FROM table_columns WHERE table_name=? ORDER BY ord', (table_name,))]


def _resolve_col(cols: list[dict], wanted: str, table_label: str = '') -> dict:
    w = wanted.strip()
    for c in cols:
        if c['col_name'] == w or c['original_name'] == w:
            return c
    low = w.casefold()
    for c in cols:
        if c['col_name'].casefold() == low or c['original_name'].casefold() == low:
            return c
    norm = _ident(w)
    for c in cols:
        if c['col_name'] == norm:
            return c
    hint = f' in {table_label}' if table_label else ''
    raise AtlasError(f'Unknown column "{wanted}"{hint}. Available: ' + ', '.join(c['col_name'] for c in cols[:20]))


# --- Public query APIs -------------------------------------------------------

def _resolve_list_scope(index: Path, scope: str, allowed_paths=None) -> tuple[str, str]:
    raw = (scope or '').strip()
    if raw in ('', '.', 'root'):
        return '', 'root'
    if (Path(index) / 'atlas.sqlite').is_file():
        from . import guides, view
        role_obj = allowed_paths if hasattr(allowed_paths, 'allows_table') else None
        loc = view.localize(index, [raw])[0]
        prefix = guides.scope_of(index, loc, role=role_obj)
        return prefix, (prefix or 'root')
    norm = raw.replace('\\', '/').strip()
    if norm.startswith('./'):
        norm = norm[2:]
    norm = norm.strip('/')
    return norm, (norm or 'root')


def list_tables(index: Path, allowed_paths=None, *, scope: str = '', offset: int = 0,
                max_chars: int | None = None, full: bool | None = None) -> dict:
    if offset < 0:
        raise AtlasError('--offset must be non-negative.')
    if max_chars is not None and not 600 <= max_chars <= 200000:
        raise AtlasError('--max-chars must be 600–200000.')
    effective_full = (max_chars is None) if full is None else bool(full)
    budget = max_chars if max_chars is not None else (None if effective_full else 8000)
    scope_prefix, scope_label = _resolve_list_scope(index, scope, allowed_paths)
    if not has_tables(index):
        if offset > 0:
            raise AtlasError('--offset out of range.')
        return {
            'tables': [], 'joins': [], 'count': 0, 'returned': 0, 'sources_count': 0,
            'total_joins': 0, 'joins_omitted': 0, 'offset': 0, 'continua_offset': None,
            'scope': scope_label, 'full': effective_full,
        }
    snap_folders = _read_snapshot_folders(index)
    scope_in_snapshot = bool(scope_prefix and in_snapshot_folder(scope_prefix + '/_', snap_folders))
    with connect_tables(index) as tdb:
        all_visible = [
            dict(r) for r in tdb.execute('SELECT * FROM tables_catalog ORDER BY source_path, name')
            if _allowed(r['source_path'], allowed_paths, r['name'])
        ]
        visible_all = {r['name'] for r in all_visible}
        if scope_prefix:
            scoped = [
                r for r in all_visible
                if r['source_path'] == scope_prefix or r['source_path'].startswith(scope_prefix + '/')
            ]
        else:
            scoped = list(all_visible)

        def _row_is_snap(r):
            return int(r['is_snapshot']) if 'is_snapshot' in r else int(in_snapshot_folder(r['source_path'], snap_folders))

        if not scope_in_snapshot:
            scoped.sort(key=lambda r: (_row_is_snap(r), r['source_path'], r['name']))
        else:
            scoped.sort(key=lambda r: (r['source_path'], r['name']))

        total_count = len(scoped)
        if offset > total_count or (offset > 0 and total_count == 0):
            raise AtlasError('--offset out of range.')
        sources_count = len({r['source_path'] for r in scoped})
        scoped_names = {r['name'] for r in scoped}

        all_joins = [
            dict(j) for j in tdb.execute('SELECT * FROM table_joins ORDER BY overlap_ratio DESC, left_table, right_table, left_col')
            if j['left_table'] in visible_all and j['right_table'] in visible_all
            and j['left_table'] < j['right_table']
            and (j['left_table'] in scoped_names or j['right_table'] in scoped_names)
        ]
        total_joins = len(all_joins)
        joins_cap = all_joins if effective_full else all_joins[:12]

        def _build_item(r):
            cols = _table_columns(tdb, r['name'])
            return {
                'name': r['name'],
                'source_path': r['source_path'],
                'source_sha': r['source_sha'],
                'sheet': r['sheet'],
                'row_count': r['row_count'],
                'col_count': r['col_count'],
                'primary_key_cols': json.loads(r['primary_key_cols']),
                'has_fts': bool(r['fts_table']),
                'columns': [c['col_name'] for c in cols],
                'warnings': json.loads(r['warnings']),
            }

        if budget is None:
            items = [_build_item(r) for r in scoped[offset:]]
            page_joins = joins_cap
            continua_offset = None
        else:
            join_est = sum(len(json.dumps(j, ensure_ascii=False, indent=2)) + 6 for j in joins_cap)
            join_reserve = min(join_est, budget // 3) if (joins_cap and offset == 0) else 0
            tables_limit = max(240, budget - 260 - join_reserve)
            items, used = [], 0
            for r in scoped[offset:]:
                item = _build_item(r)
                item_len = len(json.dumps(item, ensure_ascii=False, indent=2)) + 6
                if items and used + item_len > tables_limit:
                    break
                items.append(item)
                used += item_len
            cursor = offset + len(items)
            continua_offset = cursor if cursor < total_count else None
            page_joins = []
            joins_room = max(0, budget - 260 - used)
            j_used = 0
            for j in joins_cap:
                j_len = len(json.dumps(j, ensure_ascii=False, indent=2)) + 6
                if j_used + j_len > joins_room:
                    break
                page_joins.append(j)
                j_used += j_len

        return {
            'tables': items,
            'joins': page_joins,
            'count': total_count,
            'returned': len(items),
            'sources_count': sources_count,
            'total_joins': total_joins,
            'joins_omitted': max(0, total_joins - len(page_joins)),
            'offset': offset,
            'continua_offset': continua_offset,
            'scope': scope_label,
            'full': effective_full,
        }


def table_schema(index: Path, name: str, allowed_paths=None) -> dict:
    if not has_tables(index):
        raise AtlasError('No tabular sources indexed in this workspace.')
    with connect_tables(index) as tdb:
        meta_row = _get_table(tdb, name, allowed_paths)
        cols = _table_columns(tdb, meta_row['name'])
        visible = {r['name'] for r in tdb.execute('SELECT name, source_path FROM tables_catalog')
                   if _allowed(r['source_path'], allowed_paths, r['name'])}
        joins = [dict(j) for j in tdb.execute('SELECT * FROM table_joins WHERE left_table=? ORDER BY right_table, left_col',
                                              (meta_row['name'],)) if j['right_table'] in visible]
        col_out = []
        for c in cols:
            col_out.append({
                'col_name': c['col_name'],
                'original_name': c['original_name'],
                'type': c['inferred_type'],
                'distinct_count': c['distinct_count'],
                'distinct_exact': bool(c['is_filterable'] or c['is_key_candidate'] or c['distinct_count'] <= MAX_FILTER_DISTINCT),
                'null_count': c['null_count'],
                'non_numeric_rows': c['non_numeric_rows'],
                'min': c['min_val'],
                'max': c['max_val'],
                'avg': c['avg_val'],
                'is_key_candidate': bool(c['is_key_candidate']),
                'is_filterable': bool(c['is_filterable']),
                'in_fts': bool(c['in_fts']),
                'top_values': json.loads(c['top_values'])[:10],
            })
        return {
            'name': meta_row['name'],
            'source_path': meta_row['source_path'],
            'source_sha': meta_row['source_sha'],
            'sheet': meta_row['sheet'],
            'row_count': meta_row['row_count'],
            'col_count': meta_row['col_count'],
            'header_row': meta_row['header_row'],
            'primary_key_cols': json.loads(meta_row['primary_key_cols']),
            'has_fts': bool(meta_row['fts_table']),
            'warnings': json.loads(meta_row['warnings']),
            'columns': col_out,
            'candidate_joins': joins,
        }


def _parse_kv(spec: str, flag_name: str) -> tuple[str, str]:
    if '=' not in spec:
        raise AtlasError(f'{flag_name} requires COLUMN=VALUE: ' + spec)
    col, val = spec.split('=', 1)
    if not col.strip():
        raise AtlasError(f'{flag_name} requires a non-empty column name: ' + spec)
    return col.strip(), val


def _resolve_join_chain(tdb, base_table: dict, join_specs: list[str], allowed_paths=None):
    """Resolve `--join TABLE` or `--join TABLE:left_col=right_col` specs."""
    resolved = []
    available_aliases = {base_table['name']: ('t0', base_table, _table_columns(tdb, base_table['name']))}
    for idx, spec in enumerate(join_specs, 1):
        explicit_cols = None
        if ':' in spec:
            tname, col_pair = spec.split(':', 1)
            if '=' not in col_pair:
                raise AtlasError('Explicit join syntax is TABLE:left_col=right_col')
            explicit_cols = tuple(p.strip() for p in col_pair.split('=', 1))
        else:
            tname = spec
        target = _get_table(tdb, tname.strip(), allowed_paths)
        target_cols = _table_columns(tdb, target['name'])
        alias = f't{idx}'
        if explicit_cols is not None:
            lalias, ltmeta, lcol = _resolve_qualified_col(explicit_cols[0], base_table['name'], available_aliases)
            rcol = _resolve_col(target_cols, explicit_cols[1], target['name'])
            # Check known cardinality if recorded
            jrow = tdb.execute(
                'SELECT cardinality FROM table_joins WHERE left_table=? AND left_col=? AND right_table=? AND right_col=?',
                (ltmeta['name'], lcol['col_name'], target['name'], rcol['col_name']),
            ).fetchone()
            card = jrow['cardinality'] if jrow else (
                'one_to_one' if lcol['is_key_candidate'] and rcol['is_key_candidate']
                else 'one_to_many' if lcol['is_key_candidate']
                else 'many_to_one' if rcol['is_key_candidate']
                else 'many_to_many'
            )
            resolved.append({
                'alias': alias, 'table': target, 'cols': target_cols,
                'left_alias': lalias, 'left_table': ltmeta['name'],
                'left_col': lcol['col_name'], 'right_col': rcol['col_name'],
                'cardinality': card, 'origin': 'explicit',
            })
        else:
            # Find candidate join from any already-joined table to target
            matches = []
            for lname, (lalias, _, _) in available_aliases.items():
                for jrow in tdb.execute(
                    'SELECT * FROM table_joins WHERE left_table=? AND right_table=? ORDER BY overlap_ratio DESC',
                    (lname, target['name']),
                ):
                    matches.append((lalias, lname, dict(jrow)))
            if not matches:
                raise AtlasError(
                    f'No inferred join key between {", ".join(available_aliases)} and {target["name"]}. '
                    f'Specify explicitly with --join {target["name"]}:LEFT_COL=RIGHT_COL.'
                )
            lalias, lname, best = matches[0]
            resolved.append({
                'alias': alias, 'table': target, 'cols': target_cols,
                'left_alias': lalias, 'left_table': lname,
                'left_col': best['left_col'], 'right_col': best['right_col'],
                'cardinality': best['cardinality'], 'origin': best['origin'],
            })
        available_aliases[target['name']] = (alias, target, target_cols)
    return resolved, available_aliases


def _resolve_qualified_col(col_spec: str, base_name: str, available_aliases: dict):
    """Resolve `col` or `table.col` across base and joined tables."""
    if '.' in col_spec:
        tpart, cpart = col_spec.split('.', 1)
        for tname, (alias, tmeta, cols) in available_aliases.items():
            if tname.casefold() == tpart.strip().casefold():
                return alias, tmeta, _resolve_col(cols, cpart, tname)
        raise AtlasError('Unknown joined table in column reference: ' + col_spec)
    # Prefer base table first
    alias, tmeta, cols = available_aliases[base_name]
    try:
        return alias, tmeta, _resolve_col(cols, col_spec, base_name)
    except AtlasError:
        pass
    hits = []
    for tname, (al, tm, cs) in available_aliases.items():
        if tname == base_name:
            continue
        try:
            hits.append((al, tm, _resolve_col(cs, col_spec, tname)))
        except AtlasError:
            pass
    if len(hits) == 1:
        return hits[0]
    if len(hits) > 1:
        raise AtlasError(f'Ambiguous column "{col_spec}" across joined tables; qualify as TABLE.{col_spec}.')
    raise AtlasError(f'Unknown column "{col_spec}" in {base_name}. Available: ' + ', '.join(c['col_name'] for c in cols[:20]))


def _fts_expr(tokens: list[str], prefix: bool = False) -> str:
    parts = []
    for t in tokens:
        safe = t.replace('"', '""')
        if prefix and len(t) >= 4 and t.isascii() and t.isalpha():
            parts.append(f'"{stem_prefix(t)}"*')
        else:
            parts.append(f'"{safe}"')
    return ' AND '.join(parts)


def _build_filter_sql(where, exact, min_vals, max_vals, base_name, available_aliases):
    clauses, params, filter_meta = [], [], []
    for item in where:
        cspec, val = _parse_kv(item, '--where')
        alias, tmeta, col = _resolve_qualified_col(cspec, base_name, available_aliases)
        cname = col['col_name']
        if exact:
            clauses.append(f'{alias}."{cname}" = ?')
            params.append(val)
        else:
            clauses.append(f'trim({alias}."{cname}") COLLATE NOCASE = trim(?)')
            params.append(val)
        filter_meta.append({'alias': alias, 'table': tmeta['name'], 'col': col, 'op': '=', 'value': val})
    for flag_name, items, cmp_op in (('--min', min_vals, '>='), ('--max', max_vals, '<=')):
        for item in items:
            cspec, val = _parse_kv(item, flag_name)
            alias, tmeta, col = _resolve_qualified_col(cspec, base_name, available_aliases)
            cname = col['col_name']
            if col['inferred_type'] in ('integer', 'real') and col['has_shadow']:
                num = _parse_number(val, allow_comma=True)
                if num is None:
                    raise AtlasError(f'{flag_name} requires a number for {cname}: {val}')
                clauses.append(f'{alias}."_n_{cname}" {cmp_op} ?')
                params.append(num)
            elif col['inferred_type'] == 'date_like' and col['has_shadow']:
                parsed = _parse_date(val)
                if parsed is None:
                    raise AtlasError(f'{flag_name} requires a valid date (YYYY-MM-DD) for {cname}: {val}')
                clauses.append(f'{alias}."_d_{cname}" {cmp_op} ?')
                params.append(parsed)
            else:
                clauses.append(f'{alias}."{cname}" {cmp_op} ?')
                params.append(val)
            filter_meta.append({'alias': alias, 'table': tmeta['name'], 'col': col, 'op': cmp_op, 'value': val})
    return clauses, params, filter_meta


def _join_sql(resolved_joins: list[dict]) -> str:
    parts = []
    for j in resolved_joins:
        parts.append(
            f'JOIN "{j["table"]["data_table"]}" {j["alias"]} '
            f'ON {j["left_alias"]}."{j["left_col"]}" = {j["alias"]}."{j["right_col"]}"'
        )
    return ' ' + ' '.join(parts) if parts else ''


def _text_match_sql(tmeta: dict, cols: list[dict], text: str | None, prefix: bool = False,
                    push_filters: list[dict] | None = None, need_score: bool = True):
    """Build filter-aware FTS5 (or indexed fallback) CTE/JOIN/WHERE/ORDER snippets.

    Never applies a top-K LIMIT before user `--where` predicates. Uses a
    MATERIALIZED CTE when computing `bm25(...)` so outer `GROUP BY` queries never
    hit SQLite's FTS5 auxiliary-function context error.
    """
    if not text or not text.strip():
        return '', '', [], [], '0'
    tokens = [t for t in query_words(text) if not t.startswith('atlasexact')]
    if not tokens:
        raise AtlasError('Query has no searchable terms.')
    if tmeta['fts_table']:
        fts_cols = [c for c in cols if c['in_fts']]
        weights = ', '.join(str(c['fts_weight']) for c in fts_cols)
        expr = _fts_expr(tokens, prefix=prefix)
        if push_filters:
            pushed = []
            for fm in push_filters:
                if fm['alias'] == 't0' and fm['op'] == '=' and fm['col'].get('in_fts'):
                    val_toks = re.findall(r'[^\W_]+', fm['value'], re.UNICODE)
                    if val_toks:
                        cname = fm['col']['col_name']
                        inner = ' '.join('"' + t.replace('"', '""') + '"' for t in val_toks[:8])
                        pushed.append(f'{cname} : ({inner})')
            if pushed:
                expr = f'({expr}) AND ' + ' AND '.join(pushed)
        if need_score:
            score_expr = f'bm25("{tmeta["fts_table"]}", {weights})' if weights else '0'
            cte = (
                f'WITH f0 AS MATERIALIZED (SELECT rowid AS _fid, {score_expr} AS _bm25 '
                f'FROM "{tmeta["fts_table"]}" WHERE "{tmeta["fts_table"]}" MATCH ?) '
            )
            return cte, 'JOIN f0 ON f0._fid = t0.rowid', [], [expr], 'f0._bm25'
        return (
            '',
            f'JOIN "{tmeta["fts_table"]}" f0 ON f0.rowid = t0.rowid',
            [f'"{tmeta["fts_table"]}" MATCH ?'],
            [expr],
            '0',
        )
    # Table without FTS5 (e.g. >200k numeric/code fact table): match tokens against key/text columns
    search_cols = [c['col_name'] for c in cols if c['is_key_candidate'] or c['inferred_type'] == 'text'][:6]
    if not search_cols:
        search_cols = [cols[0]['col_name']]
    clauses, params = [], []
    for tok in tokens:
        sub = []
        for cname in search_cols:
            sub.append(f'trim(t0."{cname}") COLLATE NOCASE = ?')
            params.append(tok)
            if len(tok) >= 3:
                sub.append(f't0."{cname}" LIKE ?')
                params.append(f'%{tok}%')
        clauses.append('(' + ' OR '.join(sub) + ')')
    return '', '', clauses, params, '0'


def _outside_filter_check(tdb, tmeta, cols, resolved_joins, text, filter_meta):
    """Universal filter-honesty check (§1.3): 0 conjunctive in filter -> N elsewhere allowed."""
    if not filter_meta:
        return None
    j_sql = _join_sql(resolved_joins)
    # Try exact conjunctive first, then prefix conjunctive if text was provided
    used_prefix = False
    cte, fts_join, text_clauses, text_params, _ = _text_match_sql(tmeta, cols, text, prefix=False, need_score=False)
    where_sql = (' WHERE ' + ' AND '.join(text_clauses)) if text_clauses else ''
    elsewhere = tdb.execute(
        f'{cte}SELECT COUNT(*) FROM "{tmeta["data_table"]}" t0 {fts_join}{j_sql}{where_sql}',
        text_params,
    ).fetchone()[0]
    if elsewhere == 0 and text:
        cte2, fts_join2, text_clauses2, text_params2, _ = _text_match_sql(tmeta, cols, text, prefix=True, need_score=False)
        if text_params2 != text_params:
            where_sql2 = (' WHERE ' + ' AND '.join(text_clauses2)) if text_clauses2 else ''
            elsewhere = tdb.execute(
                f'{cte2}SELECT COUNT(*) FROM "{tmeta["data_table"]}" t0 {fts_join2}{j_sql}{where_sql2}',
                text_params2,
            ).fetchone()[0]
            if elsewhere > 0:
                cte, fts_join, where_sql, text_params, used_prefix = cte2, fts_join2, where_sql2, text_params2, True
    if elsewhere <= 0:
        return None
    # List alternative column values ONLY for categorical columns (distinct_count <= 500, never keys/PII)
    top_locations = []
    seen_cols = set()
    for fm in filter_meta:
        col = fm['col']
        key = (fm['table'], col['col_name'])
        if key in seen_cols or not col['is_filterable'] or col['distinct_count'] > MAX_FILTER_DISTINCT:
            continue
        seen_cols.add(key)
        al = fm['alias']
        cname = col['col_name']
        rows = tdb.execute(
            f'{cte}SELECT {al}."{cname}" AS val, COUNT(*) AS n '
            f'FROM "{tmeta["data_table"]}" t0 {fts_join}{j_sql}{where_sql} '
            f'GROUP BY {al}."{cname}" ORDER BY n DESC, val LIMIT 8',
            text_params,
        ).fetchall()
        top_locations.append({
            'table': fm['table'],
            'column': cname,
            'values': [{'value': r['val'], 'count': r['n']} for r in rows if r['val']],
        })
    return {
        'in_filter': 0,
        'elsewhere_allowed': elsewhere,
        'match_mode': 'prefix_conjunctive' if used_prefix else 'conjunctive',
        'top_locations': top_locations,
    }


def _table_completeness(index: Path, tables_used: list[dict]) -> dict:
    """Provenance & stat-first freshness check for the source files backing one query/count."""
    from .index import connect, get_root, meta
    from .common import safe_child, sha_file
    changed = []
    edition = built = None
    with connect(index) as db:
        edition = meta(db, 'edition')
        built = meta(db, 'built')
        root = get_root(db, index)
        for tm in tables_used:
            srow = db.execute('SELECT size, mtime, sha FROM sources WHERE path=?', (tm['source_path'],)).fetchone()
            try:
                p = safe_child(root, tm['source_path'])
                stat = p.stat()
                if srow is not None and stat.st_size == srow['size'] and stat.st_mtime_ns == srow['mtime']:
                    continue
                if sha_file(p) != tm['source_sha']:
                    changed.append(tm['source_path'])
            except (OSError, AtlasError):
                changed.append(tm['source_path'])
    sources = [{'table': tm['name'], 'source_path': tm['source_path'], 'sha256': tm['source_sha'],
                'row_count': tm['row_count']} for tm in tables_used]
    return {
        'edition': edition,
        'built': built,
        'tables': sources,
        'changed_since_index': changed,
        'complete': not changed,
        'statement': (
            f'Computed directly on {len(tables_used)} indexed table(s) ('
            + ', '.join(f'{t["name"]}: {t["row_count"]} rows' for t in tables_used)
            + ')' + ('; CHANGED SINCE INDEX: ' + ', '.join(changed) + '. Run update.' if changed else '; sources unchanged since index.')
        ),
    }


def query_table(index: Path, name: str, text: str | None = None, where=(), exact: bool = False,
                min_vals=(), max_vals=(), joins=(), group_by: str | None = None,
                sort: str | None = None, limit: int = 20, offset: int = 0,
                max_chars: int = 8000, allowed_paths=None, *, guide: bool = True) -> dict:
    if not 1 <= limit <= 200 or offset < 0:
        raise AtlasError('--limit must be 1–200 and --offset non-negative.')
    if not 600 <= max_chars <= 200000:
        raise AtlasError('--max-chars must be 600–200000.')
    if not has_tables(index):
        raise AtlasError('No tabular sources indexed in this workspace.')

    started = time.perf_counter()
    with connect_tables(index) as tdb:
        base = _get_table(tdb, name, allowed_paths)
        base_cols = _table_columns(tdb, base['name'])
        resolved_joins, available_aliases = _resolve_join_chain(tdb, base, list(joins), allowed_paths)
        filter_clauses, filter_params, filter_meta = _build_filter_sql(
            where, exact, min_vals, max_vals, base['name'], available_aliases,
        )
        j_sql = _join_sql(resolved_joins)

        # Auto-group when joining a one_to_many detail table onto a keyed base table (prevents row explosion)
        effective_group = group_by
        auto_grouped = False
        if not effective_group and any(j['cardinality'] == 'one_to_many' for j in resolved_joins):
            pks = json.loads(base['primary_key_cols'])
            if pks:
                effective_group = f'{base["name"]}.{pks[0]}'
                auto_grouped = True

        # Build SELECT list
        select_parts = ['t0._rowid_src AS _row']
        out_cols = []
        for c in base_cols:
            select_parts.append(f't0."{c["col_name"]}" AS "{c["col_name"]}"')
            out_cols.append(c['col_name'])
        for j in resolved_joins:
            al = j['alias']
            tprefix = j['table']['name']
            for c in j['cols']:
                if c['col_name'] == j['right_col']:
                    continue
                out_name = c['col_name'] if c['col_name'] not in out_cols else f'{tprefix}__{c["col_name"]}'
                if effective_group:
                    if c['inferred_type'] in ('integer', 'real') and c['has_shadow']:
                        select_parts.append(f'MIN({al}."_n_{c["col_name"]}") AS "{out_name}__min"')
                        select_parts.append(f'MAX({al}."_n_{c["col_name"]}") AS "{out_name}__max"')
                        out_cols.extend([f'{out_name}__min', f'{out_name}__max'])
                    elif c['is_filterable'] and len(out_cols) < 24:
                        select_parts.append(f'COUNT(DISTINCT {al}."{c["col_name"]}") AS "{out_name}__distinct"')
                        out_cols.append(f'{out_name}__distinct')
                else:
                    select_parts.append(f'{al}."{c["col_name"]}" AS "{out_name}"')
                    out_cols.append(out_name)
        if effective_group:
            select_parts.append('COUNT(*) AS _group_rows')
            out_cols.append('_group_rows')

        group_sql = ''
        if effective_group:
            gal, _, gcol = _resolve_qualified_col(effective_group, base['name'], available_aliases)
            group_sql = f' GROUP BY {gal}."{gcol["col_name"]}"'

        # Execute with exact conjunctive first; if 0 hits and text given, try prefix conjunctive
        match_mode = 'filtered' if not text else 'conjunctive'
        need_bm25 = bool(text and base['fts_table'] and (not sort or sort == 'relevance'))
        cte_sql, fts_join, text_clauses, text_params, score_expr = _text_match_sql(
            base, base_cols, text, prefix=False, push_filters=filter_meta, need_score=need_bm25,
        )

        def _order_sql(s_expr: str) -> str:
            if not sort or sort == 'relevance':
                if need_bm25:
                    rank_expr = f'MIN({s_expr})' if effective_group else s_expr
                    return f' ORDER BY {rank_expr}, t0.rowid'
                return ' ORDER BY t0.rowid'
            if ':' in sort:
                col_part, direction = sort.rsplit(':', 1)
                direction = direction.upper()
                if direction not in ('ASC', 'DESC'):
                    raise AtlasError('--sort direction must be asc or desc: ' + sort)
            else:
                col_part, direction = sort, 'ASC'
            sal, _, scol = _resolve_qualified_col(col_part, base['name'], available_aliases)
            cname = scol['col_name']
            if scol['inferred_type'] in ('integer', 'real') and scol['has_shadow']:
                expr = f'MIN({sal}."_n_{cname}")' if effective_group else f'{sal}."_n_{cname}"'
                return f' ORDER BY ({expr} IS NULL), {expr} {direction}, t0.rowid'
            if scol['inferred_type'] == 'date_like' and scol['has_shadow']:
                expr = f'MIN({sal}."_d_{cname}")' if effective_group else f'{sal}."_d_{cname}"'
                return f' ORDER BY ({expr} IS NULL), {expr} {direction}, t0.rowid'
            expr = f'{sal}."{cname}"'
            return f' ORDER BY {expr} COLLATE NOCASE {direction}, t0.rowid'

        def _run(cte, fj, tc, tp, se):
            all_clauses = tc + filter_clauses
            all_params = tp + filter_params
            w_sql = (' WHERE ' + ' AND '.join(all_clauses)) if all_clauses else ''
            o_sql = _order_sql(se)
            sql = (
                f'{cte}SELECT {", ".join(select_parts)} '
                f'FROM "{base["data_table"]}" t0 {fj}{j_sql}{w_sql}{group_sql}{o_sql} '
                f'LIMIT ? OFFSET ?'
            )
            rows = tdb.execute(sql, [*all_params, limit + 1, offset]).fetchall()
            has_more = len(rows) > limit
            return rows[:limit], has_more

        raw_rows, has_more = _run(cte_sql, fts_join, text_clauses, text_params, score_expr)
        direct_count = len(raw_rows)
        if not raw_rows and text:
            cte2, fj2, tc2, tp2, se2 = _text_match_sql(
                base, base_cols, text, prefix=True, push_filters=filter_meta, need_score=need_bm25,
            )
            if tp2 != text_params:
                raw_rows, has_more = _run(cte2, fj2, tc2, tp2, se2)
                if raw_rows:
                    match_mode = 'prefix_conjunctive'
                    direct_count = len(raw_rows)

        # Confirmed bridges (terms / table_filter targeting this table): expand without starving direct matches.
        row_via_map = {}
        applied_bridges = []
        if text:
            from . import bridges as bridges_mod
            role_obj = allowed_paths if hasattr(allowed_paths, 'allows_table') else None
            matched_bridges = bridges_mod.match_query(index, text, role=role_obj)
            relevant = [
                b for b in matched_bridges
                if b['target_kind'] == 'terms'
                or (b['target_kind'] == 'table_filter'
                    and b['target_spec'].split(':', 1)[0].strip().casefold() == base['name'].casefold())
            ]
            if relevant:
                seen_rids = {r['_row'] for r in raw_rows}
                for b in relevant:
                    applied_bridges.append({
                        'id': b['id'], 'via': b['via'], 'phrases': b['matched_phrases'],
                        'target_kind': b['target_kind'], 'target_spec': b['target_spec'],
                    })
                    if len(raw_rows) >= limit:
                        continue
                    extra_rows = []
                    if b['target_kind'] == 'table_filter':
                        _, pairs = bridges_mod.parse_table_filter(b['target_spec'])
                        b_where = list(where) + [f'{c}={v}' for c, v in pairs]
                        bf_clauses, bf_params, _ = _build_filter_sql(
                            b_where, exact, min_vals, max_vals, base['name'], available_aliases,
                        )
                        w_sql = (' WHERE ' + ' AND '.join(bf_clauses)) if bf_clauses else ''
                        sql = (
                            f'SELECT {", ".join(select_parts)} '
                            f'FROM "{base["data_table"]}" t0 {j_sql}{w_sql}{group_sql} ORDER BY t0.rowid '
                            f'LIMIT ? OFFSET ?'
                        )
                        extra_rows = tdb.execute(sql, [*bf_params, limit, offset]).fetchall()
                    elif b['target_kind'] == 'terms':
                        for pref_flag in (False, True):
                            b_cte, b_fj, b_tc, b_tp, b_se = _text_match_sql(
                                base, base_cols, b['target_spec'], prefix=pref_flag,
                                push_filters=filter_meta, need_score=need_bm25,
                            )
                            cand_rows, _ = _run(b_cte, b_fj, b_tc, b_tp, b_se)
                            if cand_rows:
                                extra_rows = cand_rows
                                break
                    for er in extra_rows:
                        if er['_row'] not in seen_rids and len(raw_rows) < limit:
                            raw_rows.append(er)
                            seen_rids.add(er['_row'])
                            row_via_map[er['_row']] = b['via']
                if direct_count == 0 and raw_rows:
                    match_mode = 'via ' + ', '.join(dict.fromkeys(row_via_map.values()))

        outside = None
        if direct_count == 0 and filter_meta:
            outside = _outside_filter_check(tdb, base, base_cols, resolved_joins, text, filter_meta)

        # Compact cell truncation, collapse identical min/max pairs, & enforce char budget
        rows_out = []
        used_chars = 0
        truncated_by_budget = False
        cell_cap = 180 if limit > 1 else 600
        min_max_bases = {c[:-5] for c in out_cols if c.endswith('__min') and (c[:-5] + '__max') in out_cols}
        for r in raw_rows:
            rec = {'_row': r['_row']}
            if r['_row'] in row_via_map:
                rec['_via'] = row_via_map[r['_row']]
            skip = set()
            for c in out_cols:
                if c in skip:
                    continue
                if c.endswith('__min') and c[:-5] in min_max_bases:
                    base_c = c[:-5]
                    vmin, vmax = r[c], r[base_c + '__max']
                    if vmin == vmax:
                        rec[base_c] = vmin
                        skip.add(base_c + '__max')
                        continue
                v = r[c]
                if isinstance(v, str) and len(v) > cell_cap:
                    v = clean(v, cell_cap)
                rec[c] = v
            size_est = len(json_text(rec))
            if rows_out and used_chars + size_est > max_chars:
                truncated_by_budget = True
                break
            rows_out.append(rec)
            used_chars += size_est

        tables_used = [base] + [j['table'] for j in resolved_joins]
        warnings = list(json.loads(base['warnings']))
        for j in resolved_joins:
            if j['cardinality'] == 'many_to_many':
                warnings.append(
                    f'Join {j["left_table"]}.{j["left_col"]} = {j["table"]["name"]}.{j["right_col"]} '
                    'is many_to_many and may multiply rows.'
                )
        non_num_notes = [
            f'{c["col_name"]}: {c["non_numeric_rows"]} non-numeric/unparseable row(s)'
            for c in base_cols if c['non_numeric_rows']
        ]
        if non_num_notes:
            warnings.append('Shadow column caveats: ' + '; '.join(non_num_notes))

        from . import guides as guides_mod
        role_obj = allowed_paths if hasattr(allowed_paths, 'allows_guide') else None
        guidance = guides_mod.chain(index, [tm['source_path'] for tm in tables_used], role=role_obj) if guide else None

        return {
            'table': base['name'],
            'source_path': base['source_path'],
            'source_sha': base['source_sha'],
            'query': text,
            'match_mode': match_mode,
            'conjunctive_hits': direct_count,
            'bridges': applied_bridges,
            'joins': [{k: j[k] for k in ('left_table', 'left_col', 'right_col', 'cardinality', 'origin')} | {'right_table': j['table']['name']}
                      for j in resolved_joins],
            'grouped_by': effective_group,
            'auto_grouped': auto_grouped,
            'rows': rows_out,
            'returned': len(rows_out),
            'has_more': has_more or truncated_by_budget,
            'continua_offset': (offset + len(rows_out)) if (has_more or truncated_by_budget) else None,
            'outside_filter': outside,
            'warnings': warnings,
            'completeness': _table_completeness(index, tables_used),
            'guidance': guidance,
            'ms': round((time.perf_counter() - started) * 1000, 2),
        }


def count_table(index: Path, name: str, text: str | None = None, where=(), exact: bool = False,
                min_vals=(), max_vals=(), joins=(), by: str | None = None,
                stats: str | None = None, limit: int = 50, allowed_paths=None, *, guide: bool = True) -> dict:
    if not 1 <= limit <= 500:
        raise AtlasError('--limit must be 1–500.')
    if not has_tables(index):
        raise AtlasError('No tabular sources indexed in this workspace.')

    started = time.perf_counter()
    with connect_tables(index) as tdb:
        base = _get_table(tdb, name, allowed_paths)
        base_cols = _table_columns(tdb, base['name'])
        resolved_joins, available_aliases = _resolve_join_chain(tdb, base, list(joins), allowed_paths)
        for j in resolved_joins:
            if j['cardinality'] == 'many_to_many':
                raise AtlasError(
                    f'Refusing count over row-multiplying many_to_many join '
                    f'({j["left_table"]}.{j["left_col"]} = {j["table"]["name"]}.{j["right_col"]}). '
                    'Query the junction table directly instead.'
                )
        filter_clauses, filter_params, filter_meta = _build_filter_sql(
            where, exact, min_vals, max_vals, base['name'], available_aliases,
        )
        j_sql = _join_sql(resolved_joins)
        cte_sql, fts_join, text_clauses, text_params, _ = _text_match_sql(
            base, base_cols, text, prefix=False, push_filters=filter_meta, need_score=False,
        )

        stats_select = ''
        stats_info = None
        if stats:
            sal, stmeta, scol = _resolve_qualified_col(stats, base['name'], available_aliases)
            if scol['inferred_type'] not in ('integer', 'real') or not scol['has_shadow']:
                raise AtlasError(f'--stats requires a numeric column; "{scol["col_name"]}" is {scol["inferred_type"]}.')
            sh = f'{sal}."_n_{scol["col_name"]}"'
            stats_select = f', COUNT({sh}) AS _valid, MIN({sh}) AS _min, AVG({sh}) AS _avg, MAX({sh}) AS _max, SUM({sh}) AS _sum'
            stats_info = {'column': scol['col_name'], 'table': stmeta['name'], 'non_numeric_rows': scol['non_numeric_rows']}

        def _exec_total(cte, fj, tc, tp):
            all_c = tc + filter_clauses
            all_p = tp + filter_params
            w_sql = (' WHERE ' + ' AND '.join(all_c)) if all_c else ''
            row = tdb.execute(
                f'{cte}SELECT COUNT(*) AS _n{stats_select} FROM "{base["data_table"]}" t0 {fj}{j_sql}{w_sql}',
                all_p,
            ).fetchone()
            return row, w_sql, all_p

        match_mode = 'filtered' if not text else 'conjunctive'
        tot_row, w_sql, all_p = _exec_total(cte_sql, fts_join, text_clauses, text_params)
        if tot_row['_n'] == 0 and text:
            cte2, fj2, tc2, tp2, _ = _text_match_sql(
                base, base_cols, text, prefix=True, push_filters=filter_meta, need_score=False,
            )
            if tp2 != text_params:
                tot_row2, w_sql2, all_p2 = _exec_total(cte2, fj2, tc2, tp2)
                if tot_row2['_n'] > 0:
                    cte_sql, fts_join, tot_row, w_sql, all_p, match_mode = cte2, fj2, tot_row2, w_sql2, all_p2, 'prefix_conjunctive'

        total = tot_row['_n']
        groups = None
        if by:
            bal, _, bcol = _resolve_qualified_col(by, base['name'], available_aliases)
            bexpr = f'{bal}."{bcol["col_name"]}"'
            grows = tdb.execute(
                f'{cte_sql}SELECT {bexpr} AS _key, COUNT(*) AS _n{stats_select} '
                f'FROM "{base["data_table"]}" t0 {fts_join}{j_sql}{w_sql} '
                f'GROUP BY {bexpr} ORDER BY _n DESC, _key LIMIT ?',
                [*all_p, limit],
            ).fetchall()
            groups = []
            for r in grows:
                entry = {'value': r['_key'], 'count': r['_n']}
                if stats_info:
                    entry['stats'] = {
                        'valid': r['_valid'], 'min': r['_min'],
                        'avg': round(r['_avg'], 4) if r['_avg'] is not None else None,
                        'max': r['_max'], 'sum': round(r['_sum'], 4) if r['_sum'] is not None else None,
                    }
                groups.append(entry)

        outside = None
        if total == 0 and filter_meta:
            outside = _outside_filter_check(tdb, base, base_cols, resolved_joins, text, filter_meta)

        tables_used = [base] + [j['table'] for j in resolved_joins]
        warnings = []
        for j in resolved_joins:
            if j['cardinality'] == 'one_to_many':
                warnings.append(
                    f'Join {j["left_table"]} -> {j["table"]["name"]} is one_to_many: '
                    'count reflects joined detail rows, not unique base rows.'
                )
        from . import guides as guides_mod
        role_obj = allowed_paths if hasattr(allowed_paths, 'allows_guide') else None
        guidance = guides_mod.chain(index, [tm['source_path'] for tm in tables_used], role=role_obj) if guide else None
        out = {
            'table': base['name'],
            'source_path': base['source_path'],
            'source_sha': base['source_sha'],
            'query': text,
            'match_mode': match_mode,
            'count': total,
            'groups': groups,
            'outside_filter': outside,
            'warnings': warnings,
            'completeness': _table_completeness(index, tables_used),
            'guidance': guidance,
            'ms': round((time.perf_counter() - started) * 1000, 2),
        }
        if stats_info:
            out['stats'] = stats_info | {
                'valid': tot_row['_valid'],
                'null_or_unparseable_in_result': total - tot_row['_valid'],
                'min': tot_row['_min'],
                'avg': round(tot_row['_avg'], 4) if tot_row['_avg'] is not None else None,
                'max': tot_row['_max'],
                'sum': round(tot_row['_sum'], 4) if tot_row['_sum'] is not None else None,
            }
        return out


def probe(index: Path, query: str, scope_prefix: str = '', limit: int = 3, allowed_paths=None) -> list[dict]:
    """Fast federated probe for `consult`: returns compact tabular hints + ready CLI command."""
    if not has_tables(index) or not query or not query.strip():
        return []
    tokens = [t for t in query_words(query) if not t.startswith('atlasexact')]
    if not tokens:
        return []
    from . import bridges as bridges_mod
    role_obj = allowed_paths if hasattr(allowed_paths, 'allows_table') else None
    matched_bridges = bridges_mod.match_query(index, query, role=role_obj)
    snap_folders = _read_snapshot_folders(index)
    scope_in_snapshot = bool(scope_prefix and in_snapshot_folder(scope_prefix.rstrip('/') + '/_', snap_folders))
    live_hits, snap_hits = [], []
    direct_tables = set()
    with connect_tables(index) as tdb:
        tables = [dict(r) for r in tdb.execute('SELECT * FROM tables_catalog ORDER BY row_count ASC')]
        columns = defaultdict(list)
        for r in tdb.execute('SELECT * FROM table_columns ORDER BY table_name, ord'):
            columns[r['table_name']].append(dict(r))

        def _is_snap_tm(tm):
            return int(tm['is_snapshot']) if 'is_snapshot' in tm else int(in_snapshot_folder(tm['source_path'], snap_folders))

        # Keep visible_by_name in live-first order (unless scope is already inside a snapshot folder).
        scoped_tables = []
        for tm in tables:
            if not _allowed(tm['source_path'], allowed_paths, tm['name']):
                continue
            if scope_prefix and not (tm['source_path'] == scope_prefix or tm['source_path'].startswith(scope_prefix.rstrip('/') + '/')):
                continue
            scoped_tables.append(tm)
        if not scope_in_snapshot:
            scoped_tables.sort(key=lambda tm: (_is_snap_tm(tm), tm['row_count'], tm['name']))

        # With the vocabulary, one B-tree lookup names the tables that can match; the others are not
        # opened at all. Without it (an index built before it existed) every table is probed.
        vocab = _TermIndex(tdb, tokens) if _ready_vocab(tdb) else None
        # Partial matches need two specific words in one row: never the everyday words of the collection.
        specific = [t for t in tokens[:8] if len(t) >= 4 and _fold(t) not in DOMAIN_GENERIC]
        if len(tokens) > 2 and len(specific) >= 2:
            generic = _collection_generic(index, specific)
            specific = [t for t in specific if t not in generic]
        visible_by_name = {tm['name'].casefold(): tm for tm in scoped_tables}
        for tm in scoped_tables:
            tm_snap = _is_snap_tm(tm)
            if not scope_in_snapshot and tm_snap and len(live_hits) >= 6:
                break
            cols = columns[tm['name']]
            sample_rows = []
            mode = ''
            if tm['fts_table']:
                fts_cols = [c for c in cols if c['in_fts']]
                weights = ', '.join(str(c['fts_weight']) for c in fts_cols)
                score_expr = f'bm25("{tm["fts_table"]}", {weights})' if weights else '0'
                # Probe only high-signal key/title/category columns (weight >= 4.0) when
                # present, avoiding noisy matches buried inside long prose descriptions.
                col_prefix = _probe_columns(fts_cols)[1]

                def match(terms, prefix=False, tm=tm, col_prefix=col_prefix, score_expr=score_expr):
                    expr = _fts_expr(list(terms), prefix=prefix)
                    return tdb.execute(
                        f'SELECT t0._rowid_src, t0.* FROM "{tm["fts_table"]}" f '
                        f'JOIN "{tm["data_table"]}" t0 ON t0.rowid = f.rowid '
                        f'WHERE "{tm["fts_table"]}" MATCH ? ORDER BY {score_expr}, t0.rowid LIMIT ?',
                        (f'{col_prefix}({expr})' if col_prefix else expr, limit),
                    ).fetchall()

                probe_query_text = query
                for mname, pref in (('conjunctive', False), ('prefix_conjunctive', True)):
                    if vocab is not None and not vocab.may_match(tm['name'], tokens, pref):
                        continue
                    rows = match(tokens, pref)
                    if rows:
                        sample_rows = rows
                        mode = mname
                        break
                # Mixed prose+table question: two specific words of the question in the same row of the
                # probed columns. FTS5 states the co-occurrence; BM25 picks the rows.
                if not sample_rows and len(tokens) > 2 and len(specific) >= 2:
                    if vocab is not None:
                        present = [t for t in specific if vocab.count(tm['name'], t)]
                    else:
                        present = [t for t in specific if tdb.execute(
                            f'SELECT 1 FROM "{tm["fts_table"]}" WHERE "{tm["fts_table"]}" MATCH ? LIMIT 1',
                            (f'{col_prefix}({_fts_expr([t])})' if col_prefix else _fts_expr([t]),)).fetchone()]
                    combos = ([tuple(present[:4])] if len(present) >= 3 else []) + list(combinations(present[:4], 2))
                    for combo in combos[:7]:
                        rows = match(combo)
                        if rows:
                            sample_rows = rows
                            probe_query_text = ' '.join(combo)
                            mode = 'matching_terms: ' + probe_query_text
                            break
            else:
                # Key-only indexed probe for non-FTS fact tables (e.g. exact SKU/code lookup)
                key_cols = [c['col_name'] for c in cols if c['is_key_candidate'] or c['distinct_count'] > MAX_FILTER_DISTINCT][:2]
                code_tokens = [t for t in tokens if any(ch.isdigit() for ch in t) and len(t) >= 4]
                for kc in key_cols:
                    for tok in code_tokens[:2]:
                        rows = tdb.execute(
                            f'SELECT _rowid_src, * FROM "{tm["data_table"]}" WHERE "{kc}" = ? LIMIT ?',
                            (tok, limit),
                        ).fetchall()
                        if rows:
                            sample_rows = rows
                            mode = f'key:{kc}'
                            break
                    if sample_rows:
                        break
            if not sample_rows:
                continue
            direct_tables.add(tm['name'].casefold())
            display_cols = [c['col_name'] for c in cols[:6]]
            filter_cols = [c['col_name'] for c in cols if c['is_filterable']][:6]
            compact = [{c: clean(str(r[c]), 90) for c in display_cols} | {'_row': r['_rowid_src']} for r in sample_rows]
            q_used = probe_query_text if tm['fts_table'] else query
            q_escaped = q_used.replace('"', '\\"')
            hit = {
                'table': tm['name'],
                'source_path': tm['source_path'],
                'row_count': tm['row_count'],
                'columns': [c['col_name'] for c in cols[:10]],
                'filterable_columns': filter_cols,
                'match_mode': mode,
                'sample_rows': compact,
                'command': f'table query {tm["name"]} "{q_escaped}"',
            }
            if not scope_in_snapshot and tm_snap:
                snap_hits.append(hit)
            else:
                live_hits.append(hit)

        # Confirmed bridges targeting tables (`table_filter` or `terms`): append without starving direct hits.
        for b in matched_bridges:
            if b['target_kind'] == 'table_filter':
                try:
                    tname, pairs = bridges_mod.parse_table_filter(b['target_spec'])
                except AtlasError:
                    continue
                tm = visible_by_name.get(tname.casefold())
                if tm is None:
                    continue
                cols = _table_columns(tdb, tm['name'])
                cnames = {c['col_name'].casefold(): c['col_name'] for c in cols}
                clauses, params, cmd_where = [], [], []
                valid = True
                for col, val in pairs:
                    cn = cnames.get(col.casefold())
                    if not cn:
                        valid = False
                        break
                    clauses.append(f'LOWER(TRIM("{cn}")) = LOWER(TRIM(?))')
                    params.append(val)
                    cmd_where.append(f'--where "{cn}={val}"')
                if not valid or not clauses:
                    continue
                sample_rows = tdb.execute(
                    f'SELECT _rowid_src, * FROM "{tm["data_table"]}" WHERE ' + ' AND '.join(clauses) + ' ORDER BY rowid LIMIT ?',
                    [*params, limit],
                ).fetchall()
                if not sample_rows:
                    continue
                display_cols = [c['col_name'] for c in cols[:6]]
                compact = [{c: clean(str(r[c]), 90) for c in display_cols} | {'_row': r['_rowid_src']} for r in sample_rows]
                bhit = {
                    'table': tm['name'],
                    'source_path': tm['source_path'],
                    'row_count': tm['row_count'],
                    'match_mode': f'via: {b["via"]}',
                    'via': b['via'],
                    'sample_rows': compact,
                    'command': f'table query {tm["name"]} ' + ' '.join(cmd_where),
                }
                if not scope_in_snapshot and _is_snap_tm(tm):
                    snap_hits.append(bhit)
                else:
                    live_hits.append(bhit)
            elif b['target_kind'] == 'terms':
                btoks = [t for t in query_words(b['target_spec']) if not t.startswith('atlasexact')]
                if not btoks:
                    continue
                for tkey, tm in visible_by_name.items():
                    if tkey in direct_tables or not tm['fts_table']:
                        continue
                    cols = _table_columns(tdb, tm['name'])
                    fts_cols = [c for c in cols if c['in_fts']]
                    weights = ', '.join(str(c['fts_weight']) for c in fts_cols)
                    score_expr = f'bm25("{tm["fts_table"]}", {weights})' if weights else '0'
                    sample_rows = []
                    for pref in (False, True):
                        expr = _fts_expr(btoks, prefix=pref)
                        rows = tdb.execute(
                            f'SELECT t0._rowid_src, t0.* FROM "{tm["fts_table"]}" f '
                            f'JOIN "{tm["data_table"]}" t0 ON t0.rowid = f.rowid '
                            f'WHERE "{tm["fts_table"]}" MATCH ? ORDER BY {score_expr}, t0.rowid LIMIT ?',
                            (expr, limit),
                        ).fetchall()
                        if rows:
                            sample_rows = rows
                            break
                    if not sample_rows:
                        continue
                    display_cols = [c['col_name'] for c in cols[:6]]
                    compact = [{c: clean(str(r[c]), 90) for c in display_cols} | {'_row': r['_rowid_src']} for r in sample_rows]
                    q_escaped = b['target_spec'].replace('"', '\\"')
                    bhit = {
                        'table': tm['name'],
                        'source_path': tm['source_path'],
                        'row_count': tm['row_count'],
                        'match_mode': f'via: {b["via"]}',
                        'via': b['via'],
                        'sample_rows': compact,
                        'command': f'table query {tm["name"]} "{q_escaped}"',
                    }
                    if not scope_in_snapshot and _is_snap_tm(tm):
                        snap_hits.append(bhit)
                    else:
                        live_hits.append(bhit)
    return (live_hits + snap_hits)[:6]


def overview_tables(index: Path, scope_prefix: str = '', allowed_paths=None) -> list[dict]:
    return overview_page(index, scope_prefix, allowed_paths)[0]


def overview_page(index, scope_prefix='', allowed_paths=None, limit=None):
    """Compact summary of visible tables for `overview` and `_atlas/panorama.md`."""
    if not has_tables(index):
        return [], 0
    out = []
    with connect_tables(index) as tdb:
        rows = [dict(r) for r in tdb.execute('SELECT * FROM tables_catalog ORDER BY source_path, name')
                if _allowed(r['source_path'], allowed_paths, r['name'])]
        visible = {r['name'] for r in rows}
        if scope_prefix:
            rows = [r for r in rows if r['source_path'] == scope_prefix or r['source_path'].startswith(scope_prefix.rstrip('/') + '/')]
        for r in rows[:limit]:
            cols = _table_columns(tdb, r['name'])
            cat_groups = [
                {'column': c['col_name'], 'distinct': c['distinct_count'], 'top': json.loads(c['top_values'])[:5]}
                for c in cols if c['is_filterable'] and c['distinct_count'] >= 2
            ][:4]
            num_ranges = [
                {'column': c['col_name'], 'min': c['min_val'], 'max': c['max_val'], 'avg': c['avg_val'],
                 'non_numeric_rows': c['non_numeric_rows']}
                for c in cols if c['inferred_type'] in ('integer', 'real') and c['min_val'] is not None
            ][:4]
            joins = [
                f'{j["left_col"]}={j["right_table"]}.{j["right_col"]} ({j["cardinality"]})'
                for j in tdb.execute('SELECT * FROM table_joins WHERE left_table=?', (r['name'],))
                if j['right_table'] in visible
            ]
            out.append({
                'name': r['name'],
                'source_path': r['source_path'],
                'sheet': r['sheet'],
                'row_count': r['row_count'],
                'col_count': r['col_count'],
                'primary_key_cols': json.loads(r['primary_key_cols']),
                'columns': [c['col_name'] for c in cols],
                'top_groups': cat_groups,
                'numeric_ranges': num_ranges,
                'candidate_joins': joins,
            })
    return out, len(rows)


def preview_source(index: Path, source_path: str, budget: int = 8000, as_json: bool = False, allowed_paths=None):
    """Bounded schema + sample rows preview when `read` is called on a tabular source."""
    if not has_tables(index):
        raise AtlasError('Tabular index missing for: ' + source_path + '. Run update.')
    with connect_tables(index) as tdb:
        rows = [dict(r) for r in tdb.execute('SELECT * FROM tables_catalog WHERE source_path=? ORDER BY name', (source_path,))
                if _allowed(r['source_path'], allowed_paths, r['name'])]
        if not rows:
            raise AtlasError('Not found: ' + source_path)
        records = []
        text_parts = []
        for tm in rows:
            cols = _table_columns(tdb, tm['name'])
            sample = tdb.execute(f'SELECT _rowid_src, * FROM "{tm["data_table"]}" ORDER BY rowid LIMIT 10').fetchall()
            cnames = [c['col_name'] for c in cols]
            sample_dicts = [{'_row': s['_rowid_src']} | {c: clean(str(s[c]), 120) for c in cnames} for s in sample]
            rec = {
                'ref': 'table:' + tm['name'],
                'fonte': source_path,
                'sha256': tm['source_sha'],
                'kind': 'tabular',
                'table': tm['name'],
                'sheet': tm['sheet'],
                'row_count': tm['row_count'],
                'col_count': tm['col_count'],
                'columns': [{'name': c['col_name'], 'original': c['original_name'], 'type': c['inferred_type'],
                             'distinct': c['distinct_count'], 'non_numeric_rows': c['non_numeric_rows']} for c in cols],
                'sample_rows': sample_dicts,
                'commands': [
                    f'table schema {tm["name"]}',
                    f'table query {tm["name"]} "TERMS"',
                    f'table count {tm["name"]}',
                ],
                'avvertenze': json.loads(tm['warnings']),
            }
            records.append(rec)
            lines = [
                f'## table:{tm["name"]} · {source_path}' + (f' (sheet: {tm["sheet"]})' if tm['sheet'] else ''),
                f'Tabular source in tables.sqlite ({tm["row_count"]} rows, {tm["col_count"]} columns; sha256 {tm["source_sha"][:12]}).',
                'Columns: ' + ', '.join(f'{c["col_name"]} ({c["inferred_type"]})' for c in cols[:20]),
                'Commands: ' + '  |  '.join(rec['commands']),
                'Sample rows (first 10):',
            ]
            for s in sample_dicts:
                lines.append('  row ' + str(s['_row']) + ': ' + ' | '.join(f'{c}={s[c]}' for c in cnames[:8] if s[c] != ''))
            text_parts.append('\n'.join(lines) + '\n')
        if as_json:
            return records
        return '\n'.join(text_parts)[:budget]


# --- On-demand content-addressed row anchors (`table:NAME#KEY=VAL`) ----------

def parse_table_selector(selector: str) -> tuple[str, dict[str, str]]:
    if not selector.startswith('table:'):
        raise AtlasError('Not a table selector: ' + selector)
    body = selector[6:]
    if '#' not in body:
        return body.strip(), {}
    tname, kv_part = body.split('#', 1)
    kvs = {}
    for pair in kv_part.split('&'):
        if '=' not in pair:
            raise AtlasError('Table row anchor requires table:NAME#COL=VAL (or COL1=VAL1&COL2=VAL2): ' + selector)
        k, v = pair.split('=', 1)
        kvs[k.strip()] = v.strip()
    return tname.strip(), kvs


def make_anchor(index: Path, selector: str) -> dict:
    """Create a content-addressed binding for `table:NAME` or `table:NAME#KEY=VAL`."""
    tname, kvs = parse_table_selector(selector)
    if not has_tables(index):
        raise AtlasError('No tabular sources indexed in this workspace.')
    with connect_tables(index) as tdb:
        tm = _get_table(tdb, tname)
        cols = _table_columns(tdb, tm['name'])
        if not kvs:
            row_sha = tm['source_sha']
            return {
                'kind': 'table_anchor', 'table': tm['name'], 'path': tm['source_path'],
                'sheet': tm['sheet'], 'sha256': tm['source_sha'], 'key_values': {},
                'row_sha256': row_sha, 'raw_row_json': '', 'start': 0, 'end': 0,
                'checksum': row_sha, 'ref': 'table:' + tm['name'], 'quote': '',
            }
        clauses, params, norm_kvs = [], [], {}
        for k, v in kvs.items():
            c = _resolve_col(cols, k, tm['name'])
            clauses.append(f'"{c["col_name"]}" = ?')
            params.append(v)
            norm_kvs[c['col_name']] = v
        rows = tdb.execute(
            f'SELECT * FROM "{tm["data_table"]}" WHERE ' + ' AND '.join(clauses) + ' LIMIT 2',
            params,
        ).fetchall()
        if not rows:
            raise AtlasError('No matching row for table anchor: ' + selector)
        if len(rows) > 1:
            raise AtlasError('Table anchor matches multiple rows; specify a composite key (COL1=VAL1&COL2=VAL2): ' + selector)
        raw_row = {c['col_name']: rows[0][c['col_name']] for c in cols}
        raw_json = json_text(raw_row)
        row_sha = digest(raw_json.encode('utf-8'))
        return {
            'kind': 'table_anchor', 'table': tm['name'], 'path': tm['source_path'],
            'sheet': tm['sheet'], 'sha256': tm['source_sha'], 'key_values': norm_kvs,
            'row_sha256': row_sha, 'raw_row_json': raw_json, 'start': 0, 'end': 0,
            'checksum': row_sha, 'ref': selector, 'quote': clean(raw_json, 400),
        }


def resolve_anchor(db, index: Path, binding: dict) -> dict:
    """Reconcile a `table_anchor` binding against current `_atlas/tables.sqlite` (or prose fallback)."""
    tname = binding.get('table', '')
    kvs = binding.get('key_values') or {}
    if has_tables(index):
        with connect_tables(index) as tdb:
            tm = tdb.execute('SELECT * FROM tables_catalog WHERE name=?', (tname,)).fetchone()
            if tm is None:
                tm = tdb.execute('SELECT * FROM tables_catalog WHERE source_path=? AND sheet=?',
                                 (binding.get('path', ''), binding.get('sheet', ''))).fetchone()
            if tm is not None:
                if not kvs:
                    if tm['source_sha'] == binding['sha256']:
                        return {'state': 'exact', 'node': None, 'similarity': 1.0, 'flags': [], 'reason': 'same table revision'}
                    return {'state': 'drifted', 'node': None, 'similarity': 1.0, 'flags': ['table_changed'],
                            'reason': 'table file changed since anchor was recorded'}
                cols = _table_columns(tdb, tm['name'])
                cnames = {c['col_name'] for c in cols}
                missing_cols = [k for k in kvs if k not in cnames]
                if missing_cols:
                    return {'state': 'stale', 'node': None, 'similarity': 0.0, 'flags': ['missing_column'],
                            'reason': 'key column(s) missing in new table revision: ' + ', '.join(missing_cols)}
                clauses = [f'"{k}" = ?' for k in kvs]
                params = [kvs[k] for k in kvs]
                rows = tdb.execute(
                    f'SELECT * FROM "{tm["data_table"]}" WHERE ' + ' AND '.join(clauses) + ' LIMIT 2',
                    params,
                ).fetchall()
                if not rows:
                    return {'state': 'stale', 'node': None, 'similarity': 0.0, 'flags': ['row_deleted'],
                            'reason': 'anchored row no longer exists in ' + tm['name']}
                if len(rows) > 1:
                    return {'state': 'stale', 'node': None, 'similarity': 0.0, 'flags': ['ambiguous'],
                            'reason': 'anchored key now matches multiple rows in ' + tm['name']}
                cur_row = {c['col_name']: rows[0][c['col_name']] for c in cols}
                cur_sha = digest(json_text(cur_row).encode('utf-8'))
                if cur_sha == binding.get('row_sha256'):
                    if tm['source_sha'] == binding['sha256']:
                        return {'state': 'exact', 'node': None, 'similarity': 1.0, 'flags': [], 'reason': 'same source revision and row'}
                    return {'state': 'relocated', 'node': None, 'similarity': 1.0, 'flags': [],
                            'reason': 'identical row in new revision of ' + tm['name']}
                old_row = json.loads(binding.get('raw_row_json') or '{}')
                changed = sorted(k for k in set(old_row) | set(cur_row) if old_row.get(k) != cur_row.get(k))
                return {
                    'state': 'drifted', 'node': None, 'similarity': 0.8,
                    'flags': ['row_changed'] + [f'col:{c}' for c in changed[:8]],
                    'reason': f'row values changed in {tm["name"]} ({", ".join(changed[:8])})',
                }
    # Prose-to-tabular / tabular-to-prose transition fallback: check if source is now prose
    src = db.execute('SELECT id, path FROM sources WHERE path=? AND status="ok"', (binding.get('path', ''),)).fetchone()
    if src is not None:
        key_terms = [v for v in kvs.values() if v]
        if key_terms:
            expr = ' AND '.join('"' + t.replace('"', '""') + '"' for t in key_terms[:4])
            hit = db.execute(
                'SELECT search.rowid FROM search JOIN nodes n ON n.id=search.rowid WHERE search MATCH ? AND n.sid=? LIMIT 1',
                (expr, src['id']),
            ).fetchone()
            if hit:
                return {'state': 'drifted', 'node': hit[0], 'similarity': 0.7, 'flags': ['format_transition'],
                        'reason': 'source moved from tabular to prose; matching passage found'}
        return {'state': 'stale', 'node': None, 'similarity': 0.0, 'flags': ['format_transition'],
                'reason': 'source moved from tabular to prose; row anchor needs review'}
    return {'state': 'stale', 'node': None, 'similarity': 0.0, 'flags': ['table_missing'],
            'reason': 'anchored table or source is no longer present'}


# --- Text formatters for CLI -------------------------------------------------

def format_list(data: dict, max_chars: int = 8000, full: bool = False) -> str:
    if not 600 <= max_chars <= 200000:
        raise AtlasError('--max-chars must be 600–200000.')
    scope = data.get('scope', 'root')
    if not data['tables']:
        if scope and scope != 'root':
            return f'No tabular sources indexed in scope "{scope}".\n'
        return 'No tabular sources indexed in this workspace.\n'
    offset = int(data.get('offset', 0))
    total_count = int(data.get('count', len(data['tables'])))
    sources_count = int(data.get('sources_count') or len({t['source_path'] for t in data['tables']}))
    joins = data.get('joins') or []
    total_joins = int(data.get('total_joins', len(joins)))
    shown_joins = joins if full else joins[:12]

    scope_hdr = f' · scope {scope}' if scope and scope != 'root' else ''
    off_hdr = f' · offset {offset}' if offset else ''
    header = f'# Tables ({total_count} in {sources_count} file(s){scope_hdr}{off_hdr})'

    # Pre-count tables per source_path within the current slice so multi-sheet files group compactly.
    src_counts = Counter(t['source_path'] for t in data['tables'])
    src_rows = defaultdict(int)
    for t in data['tables']:
        src_rows[t['source_path']] += int(t['row_count'])

    # Pre-render candidate joins block (capped to 12 unless full) and reserve up to 1/3 budget on page 1.
    join_lines = [
        f'- {j["left_table"]}.{j["left_col"]} = {j["right_table"]}.{j["right_col"]} '
        f'({j["cardinality"]}, overlap {j["overlap_ratio"]:.0%})'
        for j in shown_joins
    ]
    joins_est = (sum(len(ln) + 1 for ln in join_lines) + 80) if join_lines else 0
    join_reserve = min(joins_est, max_chars // 3) if (join_lines and offset == 0) else 0
    footer_reserve = 130
    tables_budget = max(240, max_chars - footer_reserve - join_reserve)

    lines = [header]
    used = len(header) + 1
    current_src = None
    emitted = 0
    for t in data['tables']:
        src = t['source_path']
        pk = ', '.join(t['primary_key_cols']) or 'none'
        sheet = f' [sheet: {t["sheet"]}]' if t['sheet'] else ''
        fts_part = f', fts={"yes" if t["has_fts"] else "no"}' if full else ''
        pending = []
        if src_counts[src] > 1:
            if src != current_src:
                pending.append(f'- {src} ({src_counts[src]} tables, {src_rows[src]} rows):')
            pending.append(f'  - {t["name"]}{sheet}: {t["row_count"]} rows, {t["col_count"]} cols, keys=[{pk}]{fts_part}')
        else:
            pending.append(f'- {src} → {t["name"]}{sheet}: {t["row_count"]} rows, {t["col_count"]} cols, keys=[{pk}]{fts_part}')
        added_len = sum(len(ln) + 1 for ln in pending)
        if emitted > 0 and used + added_len > tables_budget:
            break
        lines.extend(pending)
        used += added_len
        current_src = src
        emitted += 1

    next_offset = offset + emitted
    has_more = next_offset < total_count
    if not has_more and data.get('continua_offset') is not None:
        next_offset = data['continua_offset']
        has_more = True

    footer_line = ''
    if has_more:
        scope_flag = f' --scope "{scope}"' if scope and scope != 'root' else ''
        budget_flag = f' --max-chars {max_chars}' if max_chars != 8000 else ''
        full_flag = ' --full' if full else ''
        footer_line = (
            f'More tables available ({emitted} shown from offset {offset} of {total_count}): '
            f'repeat with --offset {next_offset}{scope_flag}{budget_flag}{full_flag}'
        )

    if join_lines:
        j_head = '\nCandidate joins (origin=inferred_key):'
        foot_len = (len(footer_line) + 2) if footer_line else 0
        more_j_reserve = 64
        if used + len(j_head) + 1 + len(join_lines[0]) + 1 + foot_len <= max_chars:
            lines.append(j_head)
            used += len(j_head) + 1
            emitted_joins = 0
            for ln in join_lines:
                if used + len(ln) + 1 + foot_len + more_j_reserve > max_chars:
                    break
                lines.append(ln)
                used += len(ln) + 1
                emitted_joins += 1
            omitted_j = max(0, total_joins - emitted_joins)
            if omitted_j > 0:
                hint = 'raise --max-chars' if full else 'pass --full'
                om_line = f'  … +{omitted_j} more candidate join(s): {hint}.'
                if used + len(om_line) + 1 + foot_len <= max_chars:
                    lines.append(om_line)
                    used += len(om_line) + 1
    elif total_joins > 0:
        om_line = f'\nCandidate joins omitted ({total_joins}): pass --full or raise --max-chars.'
        foot_len = (len(footer_line) + 2) if footer_line else 0
        if used + len(om_line) + 1 + foot_len <= max_chars:
            lines.append(om_line)
            used += len(om_line) + 1

    if footer_line:
        lines.append('\n' + footer_line)
    return '\n'.join(lines) + '\n'


def format_schema(data: dict) -> str:
    lines = [
        f'# Table schema: {data["name"]}',
        f'Source: {data["source_path"]} (sha256 {data["source_sha"][:12]})'
        + (f' · sheet "{data["sheet"]}"' if data['sheet'] else ''),
        f'Rows: {data["row_count"]} · Columns: {data["col_count"]} · Header row: {data["header_row"]} · FTS5: {"yes" if data["has_fts"] else "no"}',
    ]
    if data['warnings']:
        lines.append('Warnings: ' + ' | '.join(data['warnings']))
    lines.append('')
    for c in data['columns']:
        flags = []
        if c['is_key_candidate']:
            flags.append('key')
        if c['is_filterable']:
            flags.append('filterable')
        if c['in_fts']:
            flags.append('fts')
        stats = ''
        if c['min'] is not None:
            stats = f' · range {c["min"]}..{c["max"]}' + (f' (avg {c["avg"]:.2f})' if c['avg'] is not None else '')
        if c['non_numeric_rows']:
            stats += f' · {c["non_numeric_rows"]} unparseable'
        orig = f' [header: "{c["original_name"]}"]' if c['original_name'] != c['col_name'] else ''
        d_str = str(c['distinct_count']) if c.get('distinct_exact', True) else f'>{MAX_FILTER_DISTINCT}'
        lines.append(
            f'- {c["col_name"]}{orig}: {c["type"]} · distinct={d_str}'
            f' · nulls={c["null_count"]}{stats}'
            + (f' · ({", ".join(flags)})' if flags else '')
        )
        if c['top_values']:
            lines.append('    top: ' + ', '.join(f'{clean(str(v), 35)} ({n})' for v, n in c['top_values'][:6]))
    if data['candidate_joins']:
        lines.append('\nCandidate joins (origin=inferred_key):')
        for j in data['candidate_joins']:
            lines.append(f'- {j["left_col"]} = {j["right_table"]}.{j["right_col"]} ({j["cardinality"]}, overlap {j["overlap_ratio"]:.0%})')
    return '\n'.join(lines) + '\n'


def format_query(data: dict) -> str:
    from . import guides as guides_mod
    prefix = guides_mod.format_chain(data['guidance']) if data.get('guidance') else ''
    lines = [
        f'# Table query: {data["table"]}' + (f' "{clean(data["query"], 80)}"' if data['query'] else ''),
        data['completeness']['statement'],
        f'Returned {data["returned"]} row(s) ({data["match_mode"]}, {data["ms"]} ms)'
        + (f' · grouped by {data["grouped_by"]}' + (' (auto)' if data['auto_grouped'] else '') if data['grouped_by'] else '')
        + '.',
    ]
    for w in data['warnings']:
        lines.append('! ' + w)
    if data['outside_filter']:
        of = data['outside_filter']
        lines.append(f'[OUTSIDE FILTER] 0 matches in filter, but {of["elsewhere_allowed"]} match(es) exist elsewhere in allowed rows.')
        for loc in of['top_locations']:
            vals = ', '.join(f'{clean(str(v["value"]), 35)} ({v["count"]})' for v in loc['values'][:6])
            if vals:
                lines.append(f'  {loc["table"]}.{loc["column"]}: {vals}')
    for row in data['rows']:
        parts = [f'{k}={v}' for k, v in row.items() if k not in ('_row', '_via') and v not in ('', None)]
        via = f' · via: {row["_via"]}' if row.get('_via') else ''
        lines.append(f'- [row {row["_row"]}{via}] ' + ' | '.join(parts))
    if data['continua_offset'] is not None:
        lines.append(f'More rows available: repeat with --offset {data["continua_offset"]}')
    return prefix + '\n'.join(lines) + '\n'


def format_count(data: dict) -> str:
    from . import guides as guides_mod
    prefix = guides_mod.format_chain(data['guidance']) if data.get('guidance') else ''
    lines = [
        f'# Table count: {data["table"]}' + (f' "{clean(data["query"], 80)}"' if data['query'] else ''),
        data['completeness']['statement'],
        f'Count: {data["count"]} ({data["match_mode"]}, {data["ms"]} ms).',
    ]
    for w in data['warnings']:
        lines.append('! ' + w)
    if data.get('stats'):
        st = data['stats']
        lines.append(
            f'Stats ({st["table"]}.{st["column"]}): valid={st["valid"]}, '
            f'min={st["min"]}, avg={st["avg"]}, max={st["max"]}, sum={st["sum"]}'
            + (f', unparseable/null in result={st["null_or_unparseable_in_result"]}' if st['null_or_unparseable_in_result'] else '')
            + (f' (table non_numeric_rows={st["non_numeric_rows"]})' if st['non_numeric_rows'] else '')
        )
    if data['outside_filter']:
        of = data['outside_filter']
        lines.append(f'[OUTSIDE FILTER] 0 matches in filter, but {of["elsewhere_allowed"]} match(es) exist elsewhere in allowed rows.')
        for loc in of['top_locations']:
            vals = ', '.join(f'{clean(str(v["value"]), 35)} ({v["count"]})' for v in loc['values'][:6])
            if vals:
                lines.append(f'  {loc["table"]}.{loc["column"]}: {vals}')
    if data.get('groups') is not None:
        lines.append('')
        for g in data['groups']:
            extra = ''
            if 'stats' in g:
                s = g['stats']
                extra = f' · min={s["min"]} avg={s["avg"]} max={s["max"]}'
            lines.append(f'- {clean(str(g["value"]), 80) or "(empty)"}: {g["count"]}{extra}')
    return prefix + '\n'.join(lines) + '\n'


def format_probe(hits: list[dict]) -> str:
    if not hits:
        return ''
    lines = ['[TABULAR MATCHES — structured rows in tables.sqlite; run the table command for exact filters/counts]']
    for h in hits:
        lines.append(f'- {h["table"]} ({h["row_count"]} rows, {h["source_path"]}, {h["match_mode"]})  →  {h["command"]}')
        fcols = h.get('filterable_columns') or []
        cols = h.get('columns') or []
        if cols:
            hint = 'columns: ' + ', '.join(cols[:8]) + (f'  |  --where cols: {", ".join(fcols[:5])}' if fcols else '')
            lines.append('    ' + hint)
        for row in h['sample_rows'][:3]:
            parts = [f'{k}={v}' for k, v in row.items() if k != '_row' and v not in ('', None)]
            lines.append('    row ' + str(row['_row']) + ': ' + clean(' | '.join(parts), 180))
    return '\n'.join(lines) + '\n\n'
