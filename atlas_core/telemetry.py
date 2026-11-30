"""Opt-in PII-redacted usage/error telemetry and hardened review queue (`_atlas/telemetry.sqlite`).

Design invariants (docs/DESIGN_V05.md §3.2, docs/DESIGN_V06.md §3 S4.1, Constraint R6):
- Uses a minimal WAL-mode SQLite database (`_atlas/telemetry.sqlite`) with 3 indexed
  tables (`queries`, `errors`, `review_queue`), eliminating `.telemetry.lock` and
  `O(N)` full-file JSONL rewrites.
- Strict opt-in write discipline (Constraint R6):
  * `queries` writes ONLY when `[telemetry] enabled = true` in `atlas.toml`.
  * `errors` writes ONLY when `[telemetry] enabled = true` OR `log_errors = true`.
  * Read-only consultations on opt-out or bare indexes never create or write
    `telemetry.sqlite`.
  * `flag` / `flag_for_review` remains available even when usage telemetry is off,
    writing strictly to the inert `review_queue` table with rate limits and
    `trust = "untrusted_external"` for `readonly` roles.
- Legacy `_atlas/usage.jsonl` and `_atlas/review_queue.jsonl` files from v0.5 are
  auto-migrated idempotently once into `telemetry.sqlite`.
- Source text is NEVER stored in usage logs, error logs, or review flags; deterministic
  PII scrubbing masks emails, IBANs, tax IDs, phone numbers, long numeric IDs, and
  high-cardinality tabular key values before writing to disk.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import time
import tomllib

from .common import AtlasError, clean

FLAG_REASONS = (
    'no_answer',
    'missing_info',
    'wrong_terminology',
    'ambiguous_scope',
    'outdated_source',
    'possible_error',
    'wrong_answer',
    'escalated',
    'other',
)

DEFAULT_CONFIG = {
    'enabled': False,
    'log_errors': False,
    'max_entries': 10000,
    'max_days': 90,
    'max_mib': 10.0,
    'flag_max_per_session': 5,
    'flag_max_per_hour': 20,
    'session_window_seconds': 900,
}

# Bit flags stored in `PRAGMA user_version` (avoids a 4th metadata table).
_UV_SCHEMA = 1
_UV_MIGRATED_USAGE = 2
_UV_MIGRATED_QUEUE = 4

PRUNE_INTERVAL = 200
_SEARCH_COMMANDS = frozenset({'consult', 'search', 'table_query', 'table_count'})

TELEMETRY_SCHEMA = """
CREATE TABLE IF NOT EXISTS queries (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT NOT NULL,
  session_id TEXT NOT NULL,
  role TEXT NOT NULL,
  model TEXT NOT NULL DEFAULT '',
  command TEXT NOT NULL,
  query_redacted TEXT NOT NULL DEFAULT '',
  filters_json TEXT NOT NULL DEFAULT '{}',
  hit_count INTEGER NOT NULL DEFAULT 0,
  conjunctive_hits INTEGER NOT NULL DEFAULT 0,
  outside_filter_hits INTEGER NOT NULL DEFAULT 0,
  bridges_json TEXT NOT NULL DEFAULT '[]',
  ms REAL NOT NULL DEFAULT 0.0,
  refs_read_json TEXT NOT NULL DEFAULT '[]'
);
CREATE INDEX IF NOT EXISTS queries_ts ON queries(ts);
CREATE INDEX IF NOT EXISTS queries_role ON queries(role, ts);
CREATE INDEX IF NOT EXISTS queries_session ON queries(session_id, role);

CREATE TABLE IF NOT EXISTS errors (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT NOT NULL,
  session_id TEXT NOT NULL,
  role TEXT NOT NULL,
  command TEXT NOT NULL,
  error_kind TEXT NOT NULL,
  message_redacted TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS errors_ts ON errors(ts);
CREATE INDEX IF NOT EXISTS errors_role ON errors(role, ts);
CREATE INDEX IF NOT EXISTS errors_session ON errors(session_id);

CREATE TABLE IF NOT EXISTS review_queue (
  id TEXT PRIMARY KEY,
  ts TEXT NOT NULL,
  session_id TEXT NOT NULL,
  role TEXT NOT NULL,
  source TEXT NOT NULL DEFAULT 'manual_flag',
  friction_kind TEXT NOT NULL DEFAULT '',
  trust TEXT NOT NULL DEFAULT 'owner_admin',
  reason TEXT NOT NULL DEFAULT 'other',
  topic TEXT NOT NULL DEFAULT '',
  note TEXT NOT NULL DEFAULT '',
  query_redacted TEXT NOT NULL DEFAULT '',
  filters_json TEXT NOT NULL DEFAULT '{}',
  cited_refs_json TEXT NOT NULL DEFAULT '[]',
  metrics_json TEXT NOT NULL DEFAULT '{}',
  status TEXT NOT NULL DEFAULT 'open',
  resolved_by TEXT,
  resolved_at TEXT
);
CREATE INDEX IF NOT EXISTS review_queue_ts ON review_queue(ts);
CREATE INDEX IF NOT EXISTS review_queue_role ON review_queue(role, status, ts);
CREATE INDEX IF NOT EXISTS review_queue_session ON review_queue(session_id, role);
"""

# Deterministic PII regex patterns (ordered most-specific first)
_EMAIL_RE = re.compile(r'\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b')
_IBAN_RE = re.compile(r'\b[A-Z]{2}\d{2}(?:[\s-]?[A-Z0-9]{4}){2,7}(?:[\s-]?[A-Z0-9]{1,4})?\b')
_IT_CF_RE = re.compile(r'\b[A-Za-z]{6}\d{2}[A-Ea-eHhLlMmPpRrSsTt]\d{2}[A-Za-z]\d{3}[A-Za-z]\b')
_SSN_RE = re.compile(r'\b\d{3}-\d{2}-\d{4}\b')
_EU_VAT_RE = re.compile(r'\b(?:IT|DE|FR|ES|GB|NL|BE|AT|PT|PL|SE|DK|FI|IE)\d{8,12}\b', re.I)
_ISO_DATE_RE = re.compile(r'^(?:\d{4}[-/]\d{2}[-/]\d{2}|\d{2}[-/]\d{2}[-/]\d{4})$')
_PHONE_OR_ID_RE = re.compile(r'(?<!\w)(?:\+\d{1,3}[\s.-]?)?(?:\(?\d{2,4}\)?[\s.-]?){2,6}\d{2,4}(?!\w)')
_LONG_DIGITS_RE = re.compile(r'\b\d{8,20}\b')
_CTRL_RE = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]')

MAX_QUERY_CHARS = 500
MAX_TOPIC_CHARS = 200
MAX_NOTE_CHARS = 800
MAX_REFS = 20


class _ClosingConnection(sqlite3.Connection):
    def __exit__(self, *args):
        try:
            return super().__exit__(*args)
        finally:
            self.close()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime | None = None) -> str:
    return (dt or _now()).isoformat(timespec='seconds')


def _parse_iso(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(str(ts).replace('Z', '+00:00'))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except (ValueError, TypeError):
        return None


def _json_dumps(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(',', ':'))


def _json_loads(raw: str | None, default):
    if not raw:
        return default
    try:
        val = json.loads(raw)
        return val if isinstance(val, type(default)) else default
    except (ValueError, TypeError):
        return default


def load_config(index: Path) -> dict:
    """Read `[telemetry]` (or `[usage]`) settings from `WORKSPACE/atlas.toml`."""
    cfg = dict(DEFAULT_CONFIG)
    toml_path = Path(index).parent / 'atlas.toml'
    if not toml_path.is_file():
        return cfg
    try:
        raw = tomllib.loads(toml_path.read_text(encoding='utf-8'))
    except (OSError, tomllib.TOMLDecodeError):
        return cfg
    sec = raw.get('telemetry') if isinstance(raw.get('telemetry'), dict) else raw.get('usage')
    if not isinstance(sec, dict):
        return cfg
    if 'enabled' in sec:
        cfg['enabled'] = bool(sec['enabled'])
    if 'log_errors' in sec:
        cfg['log_errors'] = bool(sec['log_errors'])
    if 'max_entries' in sec:
        cfg['max_entries'] = max(10, int(sec['max_entries']))
    if 'max_days' in sec:
        cfg['max_days'] = max(1, int(sec['max_days']))
    if 'max_mib' in sec:
        cfg['max_mib'] = max(0.001, float(sec['max_mib']))
    if 'flag_max_per_session' in sec:
        cfg['flag_max_per_session'] = max(1, int(sec['flag_max_per_session']))
    if 'flag_max_per_hour' in sec:
        cfg['flag_max_per_hour'] = max(1, int(sec['flag_max_per_hour']))
    if 'session_window_seconds' in sec:
        cfg['session_window_seconds'] = max(60, int(sec['session_window_seconds']))
    return cfg


def resolve_session_id(explicit: str | None = None, role_name: str | None = None,
                       window_seconds: int = 900) -> str:
    """Resolve session ID from explicit arg, `SYNAPSE_SESSION`, or rolling 15-min window."""
    raw = (explicit or os.environ.get('SYNAPSE_SESSION') or '').strip()
    if raw:
        safe = re.sub(r'[^A-Za-z0-9_.:-]', '_', raw)[:64]
        if safe:
            return safe
    bucket = int(time.time()) // max(60, int(window_seconds))
    rtag = (role_name or 'admin').strip()
    return f'cli-{rtag}-{bucket}'


def resolve_model(explicit: str | None = None) -> str:
    """Resolve optional model identifier from explicit arg or `SYNAPSE_MODEL`."""
    raw = (explicit if explicit is not None else os.environ.get('SYNAPSE_MODEL') or '').strip()
    if not raw:
        return ''
    return re.sub(r'[^A-Za-z0-9_.:/@-]', '_', raw)[:80]


def _role_meta(role) -> tuple[str, bool]:
    if role is None:
        return 'admin', False
    if isinstance(role, str):
        r = role.strip()
        return (r or 'admin'), False
    return str(getattr(role, 'name', None) or 'admin'), bool(getattr(role, 'is_readonly', False))


def _mask_iban(m: re.Match) -> str:
    compact = re.sub(r'[\s-]', '', m.group(0))
    return '[IBAN]' if 15 <= len(compact) <= 34 else m.group(0)


def _mask_phone_or_id(m: re.Match) -> str:
    s = m.group(0).strip()
    if _ISO_DATE_RE.match(s):
        return s
    digits = re.sub(r'\D', '', s)
    if len(digits) < 8:
        return s
    if s.startswith('+') or any(ch in s for ch in (' ', '-', '.', '(', ')')):
        return '[PHONE]'
    return '[NUM_ID]'


def redact_text(text: str | None, max_len: int = MAX_QUERY_CHARS) -> str:
    """Deterministically scrub emails, IBANs, tax IDs, phone numbers, and long numeric IDs."""
    if not text:
        return ''
    s = _CTRL_RE.sub(' ', str(text))
    s = re.sub(r'\s+', ' ', s).strip()
    s = _EMAIL_RE.sub('[EMAIL]', s)
    s = _IBAN_RE.sub(_mask_iban, s)
    s = _IT_CF_RE.sub('[TAX_ID]', s)
    s = _SSN_RE.sub('[TAX_ID]', s)
    s = _EU_VAT_RE.sub('[TAX_ID]', s)
    s = _PHONE_OR_ID_RE.sub(_mask_phone_or_id, s)
    s = _LONG_DIGITS_RE.sub('[NUM_ID]', s)
    return s[:max_len]


def _high_cardinality_columns(index: Path, table_name: str | None) -> set[str]:
    if not table_name:
        return set()
    from . import tables
    if not tables.has_tables(index):
        return set()
    try:
        with tables.connect_tables(index) as tdb:
            tm = tdb.execute('SELECT name FROM tables_catalog WHERE lower(name)=lower(?)', (table_name,)).fetchone()
            if tm is None:
                return set()
            high = set()
            for r in tdb.execute('SELECT col_name, original_name, is_key_candidate, is_filterable, distinct_count FROM table_columns WHERE table_name=?', (tm['name'],)):
                if r['is_key_candidate'] or not r['is_filterable'] or (r['distinct_count'] or 0) > 500:
                    high.add(r['col_name'].casefold())
                    high.add(r['original_name'].casefold())
            return high
    except Exception:
        return set()


def redact_filters(index: Path, *, scope: str | None = None, table: str | None = None,
                   where=(), min_vals=(), max_vals=(), joins=()) -> dict:
    """Redact PII and high-cardinality tabular key values in filter dictionaries."""
    out = {}
    if scope and scope not in ('root', '.'):
        out['scope'] = redact_text(scope, 200)
    if table:
        out['table'] = str(table)[:100]
    high_cols = _high_cardinality_columns(index, table)

    def _scrub_pairs(items):
        cleaned = []
        for raw in items or ():
            text = str(raw)
            if '=' not in text:
                cleaned.append(redact_text(text, 120))
                continue
            col, val = text.split('=', 1)
            col_bare = col.strip().rsplit('.', 1)[-1].casefold()
            if col_bare in high_cols:
                cleaned.append(f'{col.strip()}=[REDACTED_KEY]')
            else:
                cleaned.append(f'{col.strip()}={redact_text(val.strip(), 120)}')
        return cleaned

    if where:
        out['where'] = _scrub_pairs(where)
    if min_vals:
        out['min'] = _scrub_pairs(min_vals)
    if max_vals:
        out['max'] = _scrub_pairs(max_vals)
    if joins:
        out['joins'] = [str(j)[:80] for j in joins]
    return out


def telemetry_path(index: Path) -> Path:
    return Path(index) / 'telemetry.sqlite'


def usage_path(index: Path) -> Path:
    """Legacy v0.5 JSONL path (auto-migrated once into `_atlas/telemetry.sqlite`)."""
    return Path(index) / 'usage.jsonl'


def queue_path(index: Path) -> Path:
    """Legacy v0.5 JSONL path (auto-migrated once into `_atlas/telemetry.sqlite`)."""
    return Path(index) / 'review_queue.jsonl'


def has_telemetry_db(index: Path) -> bool:
    return telemetry_path(index).is_file()


def _read_jsonl(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    out = []
    for line in path.read_text(encoding='utf-8', errors='replace').splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
            if isinstance(obj, dict):
                out.append(obj)
        except ValueError:
            continue
    return out


def _fold_legacy_queue(raw: list[dict]) -> list[dict]:
    items = {}
    order = []
    for rec in raw:
        rtype = rec.get('type', 'flag')
        if rtype == 'resolution':
            tid = rec.get('target_id')
            if tid in items:
                items[tid]['status'] = rec.get('status', 'resolved')
                items[tid]['resolved_by'] = rec.get('author')
                items[tid]['resolved_at'] = rec.get('ts')
        else:
            iid = rec.get('id')
            if iid:
                copy = dict(rec)
                copy.setdefault('status', 'open')
                if iid not in items:
                    order.append(iid)
                items[iid] = copy
    return [items[iid] for iid in order]


def _normalize_bridges(bridges_used) -> list:
    out = []
    for b in bridges_used or ():
        if isinstance(b, dict):
            item = {}
            if 'id' in b:
                item['id'] = b['id']
            if 'via' in b:
                item['via'] = str(b['via'])[:40]
            elif 'id' in b:
                item['via'] = f'bridge #{b["id"]}'
            if item:
                out.append(item)
        elif b is not None and str(b).strip():
            out.append(str(b).strip()[:40])
    return out[:20]


def _begin_immediate(db: sqlite3.Connection, retries: int = 8):
    for attempt in range(retries):
        try:
            db.execute('BEGIN IMMEDIATE')
            return
        except sqlite3.OperationalError as exc:
            msg = str(exc).lower()
            if ('locked' in msg or 'busy' in msg) and attempt + 1 < retries:
                time.sleep(0.02 * (attempt + 1))
                continue
            raise


def _init_and_migrate_db(db: sqlite3.Connection, index: Path):
    """Ensure 3-table schema exists and auto-migrate legacy JSONL files once (idempotently)."""
    uv = db.execute('PRAGMA user_version').fetchone()[0]
    ufile = usage_path(index)
    qfile = queue_path(index)
    need_schema = (uv & _UV_SCHEMA) == 0
    need_usage = (uv & _UV_MIGRATED_USAGE) == 0 and ufile.is_file()
    need_queue = (uv & _UV_MIGRATED_QUEUE) == 0 and qfile.is_file()
    if not (need_schema or need_usage or need_queue):
        return

    if need_schema:
        # Execute DDL statements inside a single transaction to avoid concurrent DDL races.
        _begin_immediate(db)
        try:
            uv = db.execute('PRAGMA user_version').fetchone()[0]
            if (uv & _UV_SCHEMA) == 0:
                for stmt in TELEMETRY_SCHEMA.split(';'):
                    s = stmt.strip()
                    if s:
                        db.execute(s)
                uv |= _UV_SCHEMA
                db.execute(f'PRAGMA user_version = {uv}')
            db.commit()
        except BaseException:
            db.rollback()
            raise

    need_usage = (uv & _UV_MIGRATED_USAGE) == 0 and ufile.is_file()
    need_queue = (uv & _UV_MIGRATED_QUEUE) == 0 and qfile.is_file()
    if not (need_usage or need_queue):
        return

    _begin_immediate(db)
    try:
        uv = db.execute('PRAGMA user_version').fetchone()[0]
        if (uv & _UV_MIGRATED_USAGE) == 0 and ufile.is_file():
            for r in _read_jsonl(ufile):
                ts = str(r.get('ts') or _iso())
                db.execute(
                    'INSERT INTO queries(ts, session_id, role, model, command, query_redacted, '
                    'filters_json, hit_count, conjunctive_hits, outside_filter_hits, bridges_json, ms, refs_read_json) '
                    'VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',
                    (
                        ts,
                        str(r.get('session_id') or 'legacy')[:64],
                        str(r.get('role') or 'admin')[:64],
                        str(r.get('model') or '')[:80],
                        str(r.get('command') or 'search')[:40],
                        str(r.get('query_redacted') or '')[:MAX_QUERY_CHARS],
                        _json_dumps(r.get('filters_redacted') if isinstance(r.get('filters_redacted'), dict) else {}),
                        int(r.get('hit_count') or 0),
                        int(r.get('conjunctive_hits') or 0),
                        int(r.get('outside_filter_hits') or 0),
                        _json_dumps(_normalize_bridges(r.get('bridges'))),
                        round(float(r.get('ms') or 0.0), 2),
                        _json_dumps(list(r.get('refs_read') or ())[:MAX_REFS]),
                    ),
                )
            uv |= _UV_MIGRATED_USAGE
        if (uv & _UV_MIGRATED_QUEUE) == 0 and qfile.is_file():
            for it in _fold_legacy_queue(_read_jsonl(qfile)):
                db.execute(
                    'INSERT OR IGNORE INTO review_queue(id, ts, session_id, role, source, friction_kind, trust, '
                    'reason, topic, note, query_redacted, filters_json, cited_refs_json, metrics_json, status, '
                    'resolved_by, resolved_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                    (
                        str(it['id']),
                        str(it.get('ts') or _iso()),
                        str(it.get('session_id') or 'legacy')[:64],
                        str(it.get('role') or 'admin')[:64],
                        str(it.get('source') or 'manual_flag')[:40],
                        str(it.get('friction_kind') or '')[:40],
                        str(it.get('trust') or 'owner_admin')[:40],
                        str(it.get('reason') or 'other')[:40],
                        str(it.get('topic') or '')[:MAX_TOPIC_CHARS],
                        str(it.get('note') or '')[:MAX_NOTE_CHARS],
                        str(it.get('query_redacted') or '')[:MAX_QUERY_CHARS],
                        _json_dumps(it.get('filters_redacted') if isinstance(it.get('filters_redacted'), dict) else {}),
                        _json_dumps(list(it.get('cited_refs') or ())[:MAX_REFS]),
                        _json_dumps(it.get('metrics') if isinstance(it.get('metrics'), dict) else {}),
                        str(it.get('status') or 'open')[:20],
                        it.get('resolved_by'),
                        it.get('resolved_at'),
                    ),
                )
            uv |= _UV_MIGRATED_QUEUE
        db.execute(f'PRAGMA user_version = {uv}')
        db.commit()
    except BaseException:
        db.rollback()
        raise


def connect_telemetry(index: Path, *, write: bool = False) -> sqlite3.Connection:
    """Open `_atlas/telemetry.sqlite` (WAL, NORMAL sync, 5s busy timeout).

    When `write=False`, never creates the file on disk (Constraint R6).
    """
    index = Path(index)
    path = telemetry_path(index).resolve()
    if not write:
        if not path.is_file():
            raise FileNotFoundError(str(path))
        db = sqlite3.connect(f'file:{path.as_posix()}?mode=ro', uri=True, timeout=5.0, factory=_ClosingConnection)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA busy_timeout=5000')
        return db

    index.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=10.0, isolation_level=None, factory=_ClosingConnection)
    db.row_factory = sqlite3.Row
    db.execute('PRAGMA busy_timeout=5000')
    for attempt in range(5):
        try:
            db.execute('PRAGMA journal_mode=WAL')
            break
        except sqlite3.OperationalError as exc:
            if ('locked' in str(exc).lower() or 'busy' in str(exc).lower()) and attempt < 4:
                time.sleep(0.02 * (attempt + 1))
                continue
            break
    try:
        db.execute('PRAGMA synchronous=NORMAL')
    except sqlite3.OperationalError:
        pass
    _init_and_migrate_db(db, index)
    return db


def migrate_legacy(index: Path) -> bool:
    """One-time idempotent migration of legacy v0.5 JSONL files into `telemetry.sqlite`.

    Does nothing (and creates no file) if neither legacy JSONL file exists (Constraint R6).
    """
    index = Path(index)
    if not usage_path(index).is_file() and not queue_path(index).is_file():
        return False
    try:
        with connect_telemetry(index, write=True):
            return True
    except (sqlite3.Error, OSError):
        return False


def _maybe_migrate_for_read(index: Path) -> bool:
    """Auto-migrate legacy JSONL files if present and not yet imported; never creates DB otherwise."""
    index = Path(index)
    has_u = usage_path(index).is_file()
    has_q = queue_path(index).is_file()
    if not (has_u or has_q):
        return False
    if has_telemetry_db(index):
        try:
            with connect_telemetry(index, write=False) as db:
                uv = db.execute('PRAGMA user_version').fetchone()[0]
            if (not has_u or (uv & _UV_MIGRATED_USAGE)) and (not has_q or (uv & _UV_MIGRATED_QUEUE)):
                return False
        except (sqlite3.Error, OSError):
            return False
    return migrate_legacy(index)


def _prune_table_unlocked(db: sqlite3.Connection, table: str, cfg: dict, now_dt: datetime, index: Path | None = None):
    cutoff = (now_dt - timedelta(days=cfg['max_days'])).strftime('%Y-%m-%dT%H:%M:%S')
    db.execute(f'DELETE FROM {table} WHERE substr(ts,1,19) < ?', (cutoff,))
    max_entries = int(cfg['max_entries'])
    cnt = db.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0]
    if cnt > max_entries:
        excess = cnt - max_entries
        db.execute(
            f'DELETE FROM {table} WHERE id IN (SELECT id FROM {table} ORDER BY id ASC LIMIT ?)',
            (excess,),
        )
        cnt = max_entries
    if index is not None and cnt > 10:
        max_bytes = int(cfg['max_mib'] * 1024 * 1024)
        try:
            sz = telemetry_path(index).stat().st_size
        except OSError:
            sz = 0
        if sz > max_bytes:
            trim = max(1, cnt // 5)
            db.execute(
                f'DELETE FROM {table} WHERE id IN (SELECT id FROM {table} ORDER BY id ASC LIMIT ?)',
                (trim,),
            )


def _should_prune(last_id: int, cfg: dict) -> bool:
    if cfg['max_entries'] <= PRUNE_INTERVAL:
        return True
    return last_id > 0 and (last_id % PRUNE_INTERVAL == 0)


def _make_queue_id(seed_parts: list) -> str:
    h = hashlib.sha256(_json_dumps(seed_parts).encode('utf-8')).hexdigest()[:10]
    return f'rq-{h}'


def _insert_queue_unlocked(db: sqlite3.Connection, entry: dict):
    db.execute(
        'INSERT OR IGNORE INTO review_queue(id, ts, session_id, role, source, friction_kind, trust, '
        'reason, topic, note, query_redacted, filters_json, cited_refs_json, metrics_json, status, '
        'resolved_by, resolved_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
        (
            entry['id'],
            entry['ts'],
            entry['session_id'],
            entry['role'],
            entry.get('source', 'manual_flag'),
            entry.get('friction_kind', ''),
            entry.get('trust', 'owner_admin'),
            entry.get('reason', 'other'),
            entry.get('topic', ''),
            entry.get('note', ''),
            entry.get('query_redacted', ''),
            _json_dumps(entry.get('filters_redacted') or {}),
            _json_dumps(entry.get('cited_refs') or []),
            _json_dumps(entry.get('metrics') or {}),
            entry.get('status', 'open'),
            entry.get('resolved_by'),
            entry.get('resolved_at'),
        ),
    )


def _evaluate_friction_unlocked(db: sqlite3.Connection, current: dict,
                                role_readonly: bool, outside_locations: list | None = None) -> list[dict]:
    """Detect mechanical friction triggers from indexed session rows and insert inert queue items."""
    sid = current['session_id']
    role_name = current['role']
    trust = 'untrusted_external' if role_readonly else 'owner_admin'

    session_rows = db.execute(
        'SELECT command, query_redacted, hit_count FROM queries WHERE session_id=? AND role=? ORDER BY id',
        (sid, role_name),
    ).fetchall()
    existing_rows = db.execute(
        "SELECT friction_kind, query_redacted FROM review_queue "
        "WHERE session_id=? AND role=? AND source='friction' AND status='open'",
        (sid, role_name),
    ).fetchall()
    existing_keys = {(sid, r['friction_kind'], r['query_redacted']) for r in existing_rows}
    existing_session_kinds = {(sid, r['friction_kind']) for r in existing_rows}

    added = []

    # Trigger 1: 0 conjunctive in-filter hits with > 0 allowed elsewhere
    if current.get('conjunctive_hits', 0) == 0 and current.get('outside_filter_hits', 0) > 0:
        key = (sid, 'outside_filter', current.get('query_redacted', ''))
        if key not in existing_keys:
            entry = {
                'id': _make_queue_id([current['ts'], sid, 'outside_filter', current['query_redacted']]),
                'type': 'flag',
                'ts': current['ts'],
                'session_id': sid,
                'role': role_name,
                'source': 'friction',
                'friction_kind': 'outside_filter',
                'trust': trust,
                'reason': 'ambiguous_scope',
                'topic': clean(current.get('query_redacted', '') or 'filtered query', MAX_TOPIC_CHARS),
                'note': f'0 conjunctive hits inside filter; {current["outside_filter_hits"]} allowed match(es) elsewhere.',
                'query_redacted': current.get('query_redacted', ''),
                'filters_redacted': current.get('filters_redacted') or {},
                'cited_refs': [],
                'metrics': {
                    'outside_filter_hits': current['outside_filter_hits'],
                    'top_locations': (outside_locations or [])[:5],
                },
                'status': 'open',
            }
            _insert_queue_unlocked(db, entry)
            added.append(entry)

    # Trigger 2: >= 2 zero-hit queries in the same session
    zero_rows = [r for r in session_rows if r['command'] in _SEARCH_COMMANDS and r['hit_count'] == 0]
    if len(zero_rows) >= 2 and (sid, 'zero_hit_streak') not in existing_session_kinds:
        queries = list(dict.fromkeys(r['query_redacted'] for r in zero_rows if r['query_redacted']))
        entry = {
            'id': _make_queue_id([current['ts'], sid, 'zero_hit_streak', len(zero_rows)]),
            'type': 'flag',
            'ts': current['ts'],
            'session_id': sid,
            'role': role_name,
            'source': 'friction',
            'friction_kind': 'zero_hit_streak',
            'trust': trust,
            'reason': 'no_answer',
            'topic': clean('; '.join(queries[:3]) or 'repeated zero-hit queries', MAX_TOPIC_CHARS),
            'note': f'{len(zero_rows)} zero-hit queries in session {sid}.',
            'query_redacted': queries[-1] if queries else current.get('query_redacted', ''),
            'filters_redacted': current.get('filters_redacted') or {},
            'cited_refs': [],
            'metrics': {'zero_hits': len(zero_rows), 'queries': queries[:6]},
            'status': 'open',
        }
        _insert_queue_unlocked(db, entry)
        added.append(entry)

    # Trigger 3: >= 6 reformulations in the same session
    distinct_queries = list(dict.fromkeys(
        r['query_redacted'] for r in session_rows
        if r['command'] in _SEARCH_COMMANDS and r['query_redacted']
    ))
    if len(distinct_queries) >= 6 and (sid, 'reformulations') not in existing_session_kinds:
        entry = {
            'id': _make_queue_id([current['ts'], sid, 'reformulations', len(distinct_queries)]),
            'type': 'flag',
            'ts': current['ts'],
            'session_id': sid,
            'role': role_name,
            'source': 'friction',
            'friction_kind': 'reformulations',
            'trust': trust,
            'reason': 'wrong_terminology',
            'topic': clean('; '.join(distinct_queries[-3:]), MAX_TOPIC_CHARS),
            'note': f'{len(distinct_queries)} query reformulations in session {sid}.',
            'query_redacted': distinct_queries[-1],
            'filters_redacted': current.get('filters_redacted') or {},
            'cited_refs': [],
            'metrics': {'reformulations': len(distinct_queries), 'queries': distinct_queries[-8:]},
            'status': 'open',
        }
        _insert_queue_unlocked(db, entry)
        added.append(entry)

    return added


def record_usage(index: Path, *, command: str, role=None, session_id: str | None = None,
                 model: str | None = None, query: str = '', filters: dict | None = None,
                 hit_count: int = 0, conjunctive_hits: int = 0, outside_filter_hits: int = 0,
                 outside_locations: list | None = None, bridges=None, ms: float = 0.0,
                 refs_read: list[str] | None = None) -> dict | None:
    """Append one PII-redacted record to `telemetry.sqlite:queries` ONLY if opted-in (R6)."""
    cfg = load_config(index)
    if not cfg['enabled']:
        return None
    now_dt = _now()
    role_name, role_readonly = _role_meta(role)
    sid = resolve_session_id(session_id, role_name, cfg['session_window_seconds'])
    model_str = resolve_model(model)
    bridges_norm = _normalize_bridges(bridges)
    refs_clean = [str(r)[:64] for r in (refs_read or ())][:MAX_REFS]
    entry = {
        'ts': _iso(now_dt),
        'session_id': sid,
        'role': role_name,
        'model': model_str,
        'command': str(command)[:40],
        'query_redacted': redact_text(query, MAX_QUERY_CHARS),
        'filters_redacted': filters or {},
        'hit_count': int(hit_count),
        'conjunctive_hits': int(conjunctive_hits),
        'outside_filter_hits': int(outside_filter_hits),
        'bridges': bridges_norm,
        'ms': round(float(ms), 2),
        'refs_read': refs_clean,
    }
    with connect_telemetry(index, write=True) as db:
        _begin_immediate(db)
        try:
            cur = db.execute(
                'INSERT INTO queries(ts, session_id, role, model, command, query_redacted, '
                'filters_json, hit_count, conjunctive_hits, outside_filter_hits, bridges_json, ms, refs_read_json) '
                'VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',
                (
                    entry['ts'],
                    entry['session_id'],
                    entry['role'],
                    entry['model'],
                    entry['command'],
                    entry['query_redacted'],
                    _json_dumps(entry['filters_redacted']),
                    entry['hit_count'],
                    entry['conjunctive_hits'],
                    entry['outside_filter_hits'],
                    _json_dumps(entry['bridges']),
                    entry['ms'],
                    _json_dumps(entry['refs_read']),
                ),
            )
            last_id = int(cur.lastrowid or 0)
            entry['id'] = last_id
            _evaluate_friction_unlocked(db, entry, role_readonly, outside_locations=outside_locations)
            if _should_prune(last_id, cfg):
                _prune_table_unlocked(db, 'queries', cfg, now_dt, index=index)
            db.commit()
        except BaseException:
            db.rollback()
            raise
    return entry


def record_error(index: Path, *, command: str, error_kind: str, message: str = '',
                 role=None, session_id: str | None = None) -> dict | None:
    """Append one PII-redacted error to `telemetry.sqlite:errors` ONLY if enabled or log_errors (R6)."""
    cfg = load_config(index)
    if not (cfg['enabled'] or cfg['log_errors']):
        return None
    now_dt = _now()
    role_name, _ = _role_meta(role)
    sid = resolve_session_id(session_id, role_name, cfg['session_window_seconds'])
    ek = re.sub(r'[^A-Za-z0-9_.-]', '_', str(error_kind or 'Error').strip())[:80] or 'Error'
    msg_redacted = redact_text(message, MAX_NOTE_CHARS)
    entry = {
        'ts': _iso(now_dt),
        'session_id': sid,
        'role': role_name,
        'command': str(command or 'unknown')[:40],
        'error_kind': ek,
        'message_redacted': msg_redacted,
    }
    with connect_telemetry(index, write=True) as db:
        _begin_immediate(db)
        try:
            cur = db.execute(
                'INSERT INTO errors(ts, session_id, role, command, error_kind, message_redacted) '
                'VALUES(?,?,?,?,?,?)',
                (
                    entry['ts'],
                    entry['session_id'],
                    entry['role'],
                    entry['command'],
                    entry['error_kind'],
                    entry['message_redacted'],
                ),
            )
            last_id = int(cur.lastrowid or 0)
            entry['id'] = last_id
            if _should_prune(last_id, cfg):
                _prune_table_unlocked(db, 'errors', cfg, now_dt, index=index)
            db.commit()
        except BaseException:
            db.rollback()
            raise
    return entry


def add_flag(index: Path, *, reason: str, topic: str, note: str = '', query: str = '',
             cited_refs=(), role=None, session_id: str | None = None,
             source: str = 'manual_flag') -> dict:
    """Append a bounded, redacted review flag to inert `telemetry.sqlite:review_queue`.

    Works even when `[telemetry].enabled` is false (or on a bare index).
    Applies rate limits for `readonly` roles and `flag_for_review`, and tags
    entries from `readonly` roles with `trust = "untrusted_external"`.
    """
    reason = (reason or '').strip()
    if reason not in FLAG_REASONS:
        raise AtlasError('Invalid flag reason: ' + reason + '. Choose: ' + ', '.join(FLAG_REASONS))
    topic_clean = redact_text(topic, MAX_TOPIC_CHARS)
    if not topic_clean:
        raise AtlasError('Flag topic must not be empty.')
    note_clean = redact_text(note, MAX_NOTE_CHARS)
    query_clean = redact_text(query, MAX_QUERY_CHARS)
    refs_clean = [re.sub(r'[^A-Za-z0-9_.:/#=-]', '', str(r))[:80] for r in (cited_refs or ()) if str(r).strip()][:MAX_REFS]

    cfg = load_config(index)
    now_dt = _now()
    role_name, role_readonly = _role_meta(role)
    sid = resolve_session_id(session_id, role_name, cfg['session_window_seconds'])
    trust = 'untrusted_external' if role_readonly else 'owner_admin'

    with connect_telemetry(index, write=True) as db:
        _begin_immediate(db)
        try:
            if role_readonly or source == 'flag_for_review':
                hour_cutoff = _iso(now_dt - timedelta(hours=1))
                in_session = db.execute(
                    "SELECT COUNT(*) FROM review_queue WHERE session_id=? AND role=? AND source != 'friction'",
                    (sid, role_name),
                ).fetchone()[0]
                in_hour = db.execute(
                    "SELECT COUNT(*) FROM review_queue WHERE role=? AND source != 'friction' AND ts >= ?",
                    (role_name, hour_cutoff),
                ).fetchone()[0]
                if in_session >= cfg['flag_max_per_session']:
                    raise AtlasError(
                        f'Review flag rate limit reached ({cfg["flag_max_per_session"]} per session for role "{role_name}").'
                    )
                if in_hour >= cfg['flag_max_per_hour']:
                    raise AtlasError(
                        f'Review flag rate limit reached ({cfg["flag_max_per_hour"]} per hour for role "{role_name}").'
                    )
            entry = {
                'id': _make_queue_id([_iso(now_dt), sid, role_name, source, reason, topic_clean, time.time_ns()]),
                'type': 'flag',
                'ts': _iso(now_dt),
                'session_id': sid,
                'role': role_name,
                'source': source,
                'friction_kind': '',
                'trust': trust,
                'reason': reason,
                'topic': topic_clean,
                'note': note_clean,
                'query_redacted': query_clean or topic_clean,
                'filters_redacted': {},
                'cited_refs': refs_clean,
                'metrics': {},
                'status': 'open',
            }
            _insert_queue_unlocked(db, entry)
            db.commit()
        except BaseException:
            db.rollback()
            raise
    return {
        'id': entry['id'],
        'ts': entry['ts'],
        'role': entry['role'],
        'trust': entry['trust'],
        'reason': entry['reason'],
        'topic': entry['topic'],
        'status': 'queued',
        'notice': 'Recorded in inert review_queue (telemetry.sqlite) for administrator review; workspace state unchanged.',
    }


def _row_to_usage(r: sqlite3.Row) -> dict:
    return {
        'id': r['id'],
        'ts': r['ts'],
        'session_id': r['session_id'],
        'role': r['role'],
        'model': r['model'],
        'command': r['command'],
        'query_redacted': r['query_redacted'],
        'filters_redacted': _json_loads(r['filters_json'], {}),
        'hit_count': r['hit_count'],
        'conjunctive_hits': r['conjunctive_hits'],
        'outside_filter_hits': r['outside_filter_hits'],
        'bridges': _json_loads(r['bridges_json'], []),
        'ms': r['ms'],
        'refs_read': _json_loads(r['refs_read_json'], []),
    }


def _row_to_queue(r: sqlite3.Row) -> dict:
    out = {
        'id': r['id'],
        'type': 'flag',
        'ts': r['ts'],
        'session_id': r['session_id'],
        'role': r['role'],
        'source': r['source'],
        'trust': r['trust'],
        'reason': r['reason'],
        'topic': r['topic'],
        'note': r['note'],
        'query_redacted': r['query_redacted'],
        'filters_redacted': _json_loads(r['filters_json'], {}),
        'cited_refs': _json_loads(r['cited_refs_json'], []),
        'metrics': _json_loads(r['metrics_json'], {}),
        'status': r['status'],
    }
    if r['friction_kind']:
        out['friction_kind'] = r['friction_kind']
    if r['resolved_by'] is not None:
        out['resolved_by'] = r['resolved_by']
    if r['resolved_at'] is not None:
        out['resolved_at'] = r['resolved_at']
    return out


def read_usage(index: Path, since_ts: str | None = None) -> list[dict]:
    """Read usage records from `telemetry.sqlite` (auto-migrating legacy JSONL once if present)."""
    index = Path(index)
    _maybe_migrate_for_read(index)
    cutoff = _parse_iso(since_ts) if since_ts else None
    if not has_telemetry_db(index):
        # Fallback read-only when legacy file is on a read-only filesystem
        items = _read_jsonl(usage_path(index))
        if cutoff is None:
            return items
        return [r for r in items if (_parse_iso(r.get('ts', '')) or cutoff) >= cutoff]
    with connect_telemetry(index, write=False) as db:
        rows = db.execute('SELECT * FROM queries ORDER BY id').fetchall()
    out = [_row_to_usage(r) for r in rows]
    if cutoff is None:
        return out
    return [r for r in out if (_parse_iso(r.get('ts', '')) or cutoff) >= cutoff]


def read_errors(index: Path, since_ts: str | None = None) -> list[dict]:
    """Read redacted error records from `telemetry.sqlite:errors`."""
    index = Path(index)
    if not has_telemetry_db(index):
        return []
    cutoff = _parse_iso(since_ts) if since_ts else None
    with connect_telemetry(index, write=False) as db:
        rows = db.execute('SELECT * FROM errors ORDER BY id').fetchall()
    out = [dict(r) for r in rows]
    if cutoff is None:
        return out
    return [r for r in out if (_parse_iso(r.get('ts', '')) or cutoff) >= cutoff]


def read_review_queue(index: Path, *, include_closed: bool = False, since_ts: str | None = None) -> list[dict]:
    """Read review queue entries from `telemetry.sqlite:review_queue`."""
    index = Path(index)
    _maybe_migrate_for_read(index)
    cutoff = _parse_iso(since_ts) if since_ts else None
    if not has_telemetry_db(index):
        items = _fold_legacy_queue(_read_jsonl(queue_path(index)))
        out = []
        for it in items:
            if not include_closed and it.get('status') != 'open':
                continue
            if cutoff is not None:
                dt = _parse_iso(it.get('ts', ''))
                if dt is not None and dt < cutoff:
                    continue
            out.append(it)
        return out
    with connect_telemetry(index, write=False) as db:
        if include_closed:
            rows = db.execute('SELECT * FROM review_queue ORDER BY rowid').fetchall()
        else:
            rows = db.execute("SELECT * FROM review_queue WHERE status = 'open' ORDER BY rowid").fetchall()
    out = []
    for r in rows:
        it = _row_to_queue(r)
        if cutoff is not None:
            dt = _parse_iso(it.get('ts', ''))
            if dt is not None and dt < cutoff:
                continue
        out.append(it)
    return out


def resolve_queue_items(index: Path, item_ids: list[str], *, status: str = 'resolved',
                        author: str = 'owner', proposal_id: int | None = None) -> int:
    """Mark review queue entries resolved/dismissed in `telemetry.sqlite:review_queue`."""
    if not item_ids:
        return 0
    if status not in ('resolved', 'dismissed'):
        raise AtlasError('Queue resolution status must be "resolved" or "dismissed".')
    ts = _iso()
    count = 0
    with connect_telemetry(index, write=True) as db:
        _begin_immediate(db)
        try:
            for iid in dict.fromkeys(str(x) for x in item_ids):
                cur = db.execute(
                    'UPDATE review_queue SET status=?, resolved_by=?, resolved_at=? WHERE id=?',
                    (status, author, ts, iid),
                )
                count += cur.rowcount
            db.commit()
        except BaseException:
            db.rollback()
            raise
    return count


def _percentile(sorted_vals: list[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return round(float(sorted_vals[0]), 2)
    idx = (len(sorted_vals) - 1) * (pct / 100.0)
    lo = int(idx)
    hi = min(len(sorted_vals) - 1, lo + 1)
    frac = idx - lo
    val = sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac
    return round(float(val), 2)


def stats(index: Path, *, days: int = 30, by: str | None = None) -> dict:
    """Aggregate operational audit stats over the last `days` from `telemetry.sqlite`."""
    if int(days) < 1:
        raise AtlasError('--days must be >= 1.')
    if by is not None and by not in ('role', 'model', 'command'):
        raise AtlasError('--by must be one of: role, model, command.')
    since_ts = _iso(_now() - timedelta(days=int(days)))
    queries = read_usage(index, since_ts=since_ts)
    errors = read_errors(index, since_ts=since_ts)
    open_queue = read_review_queue(index, include_closed=False)
    opened_in_window = read_review_queue(index, include_closed=True, since_ts=since_ts)

    def _agg(q_list: list[dict], err_count: int | None) -> dict:
        sessions = len({q['session_id'] for q in q_list if q.get('session_id')})
        total_q = len(q_list)
        search_q = [q for q in q_list if q.get('command') in _SEARCH_COMMANDS]
        zero_q = sum(1 for q in search_q if int(q.get('hit_count', 0)) == 0)
        z_rate = round(zero_q / len(search_q), 4) if search_q else 0.0
        lat = sorted(float(q.get('ms', 0.0)) for q in q_list)
        rec = {
            'sessions': sessions,
            'queries': total_q,
            'search_queries': len(search_q),
            'zero_hit_queries': zero_q,
            'zero_hit_rate': z_rate,
            'latency_ms': {
                'p50': _percentile(lat, 50),
                'p95': _percentile(lat, 95),
                'max': round(lat[-1], 2) if lat else 0.0,
            },
        }
        if err_count is not None:
            rec['errors'] = err_count
        return rec

    overall = _agg(queries, len(errors))
    err_kinds = dict(Counter(e['error_kind'] for e in errors).most_common())

    breakdown = []
    if by is not None:
        groups: dict[str, list[dict]] = defaultdict(list)
        for q in queries:
            key = (q.get(by) or '').strip() or '(unset)'
            groups[key].append(q)
        err_groups: Counter = Counter()
        if by in ('role', 'command'):
            for e in errors:
                key = (e.get(by) or '').strip() or '(unset)'
                err_groups[key] += 1
                groups.setdefault(key, [])
        for grp, q_list in sorted(groups.items(), key=lambda kv: (-len(kv[1]), kv[0])):
            ec = err_groups[grp] if by in ('role', 'command') else None
            breakdown.append({'group': grp} | _agg(q_list, ec))

    return {
        'days': int(days),
        'since_ts': since_ts,
        'by': by,
        'telemetry_db': str(telemetry_path(index)) if has_telemetry_db(index) else None,
        **overall,
        'errors_by_kind': err_kinds,
        'open_review_queue': len(open_queue),
        'review_queue_opened': len(opened_in_window),
        'breakdown': breakdown,
    }
