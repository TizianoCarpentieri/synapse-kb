"""Opt-in PII-redacted usage telemetry (`_atlas/usage.jsonl`) and hardened review queue (`_atlas/review_queue.jsonl`).

Design invariants (docs/DESIGN_V05.md §3.2 & docs/CONTRACT.md):
- Usage logging is opt-in via `[telemetry] enabled = true` in `atlas.toml`,
  bounded by max entries, max days, and max MiB. Bare indexes default to off.
- Source text is NEVER stored in usage logs or review flags.
- Deterministic PII scrubbing masks emails, IBANs, tax IDs (Codice Fiscale,
  VAT, SSN), phone numbers, long numeric IDs, and high-cardinality tabular key
  filter values before writing to disk.
- `_atlas/review_queue.jsonl` is strictly inert: appending to it never alters
  retrieval, guides, bridges, roles, notes, or `atlas.sqlite`.
- `flag_for_review` / `flag` works even when `usage.jsonl` is disabled, applies
  rate limits to `readonly` / external sessions, and tags `readonly` entries
  with `trust = "untrusted_external"`.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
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
    'other',
)

DEFAULT_CONFIG = {
    'enabled': False,
    'max_entries': 10000,
    'max_days': 90,
    'max_mib': 10.0,
    'flag_max_per_session': 5,
    'flag_max_per_hour': 20,
    'session_window_seconds': 900,
}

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


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime | None = None) -> str:
    return (dt or _now()).isoformat(timespec='seconds')


def _parse_iso(ts: str) -> datetime | None:
    try:
        dt = datetime.fromisoformat(ts.replace('Z', '+00:00'))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except (ValueError, TypeError):
        return None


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


@contextmanager
def _telemetry_lock(index: Path, wait: float = 5.0):
    """Lightweight OS file lock dedicated to telemetry/review JSONL files."""
    index = Path(index)
    index.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + wait
    with (index / '.telemetry.lock').open('a+b') as handle:
        if handle.tell() == 0:
            handle.write(b'0')
            handle.flush()
        while True:
            handle.seek(0)
            try:
                if os.name == 'nt':
                    import msvcrt
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as exc:
                if time.monotonic() >= deadline:
                    raise AtlasError('Telemetry log lock busy; retry shortly.') from exc
                time.sleep(0.03)
        yield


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


def usage_path(index: Path) -> Path:
    return Path(index) / 'usage.jsonl'


def queue_path(index: Path) -> Path:
    return Path(index) / 'review_queue.jsonl'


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


def _write_jsonl_atomic(path: Path, records: list[dict]):
    tmp = path.with_suffix('.jsonl.tmp')
    body = ''.join(json.dumps(r, ensure_ascii=False, separators=(',', ':')) + '\n' for r in records)
    tmp.write_text(body, encoding='utf-8')
    tmp.replace(path)


def _prune_usage(records: list[dict], cfg: dict, now_dt: datetime) -> list[dict]:
    cutoff = now_dt - timedelta(days=cfg['max_days'])
    kept = []
    for r in records:
        dt = _parse_iso(r.get('ts', ''))
        if dt is None or dt >= cutoff:
            kept.append(r)
    if len(kept) > cfg['max_entries']:
        kept = kept[-cfg['max_entries']:]
    max_bytes = int(cfg['max_mib'] * 1024 * 1024)
    if kept:
        encoded = [len((json.dumps(r, ensure_ascii=False, separators=(',', ':')) + '\n').encode('utf-8')) for r in kept]
        total = sum(encoded)
        idx = 0
        while total > max_bytes and idx < len(kept) - 1:
            total -= encoded[idx]
            idx += 1
        if idx:
            kept = kept[idx:]
    return kept


def _make_queue_id(seed_parts: list) -> str:
    h = hashlib.sha256(json.dumps(seed_parts, ensure_ascii=False, separators=(',', ':')).encode('utf-8')).hexdigest()[:10]
    return f'rq-{h}'


def _append_queue_unlocked(index: Path, entry: dict) -> dict:
    qfile = queue_path(index)
    with qfile.open('a', encoding='utf-8') as fh:
        fh.write(json.dumps(entry, ensure_ascii=False, separators=(',', ':')) + '\n')
    return entry


def _evaluate_friction_unlocked(index: Path, recent_usage: list[dict], current: dict,
                                role_readonly: bool, outside_locations: list | None = None) -> list[dict]:
    """Detect mechanical friction triggers from session usage and append inert queue items."""
    sid = current['session_id']
    role_name = current['role']
    trust = 'untrusted_external' if role_readonly else 'owner_admin'
    session_rows = [
        r for r in recent_usage
        if r.get('session_id') == sid and r.get('role') == role_name
    ]
    existing_items = read_review_queue(index, include_closed=False)
    existing_keys = {
        (it.get('session_id'), it.get('friction_kind'), it.get('query_redacted', ''))
        for it in existing_items if it.get('source') == 'friction'
    }
    existing_session_kinds = {
        (it.get('session_id'), it.get('friction_kind'))
        for it in existing_items if it.get('source') == 'friction'
    }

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
            _append_queue_unlocked(index, entry)
            added.append(entry)

    # Trigger 2: >= 2 zero-hit queries in the same session
    search_cmds = {'consult', 'search', 'table_query', 'table_count'}
    zero_rows = [r for r in session_rows if r.get('command') in search_cmds and r.get('hit_count', 0) == 0]
    if len(zero_rows) >= 2 and (sid, 'zero_hit_streak') not in existing_session_kinds:
        queries = list(dict.fromkeys(r.get('query_redacted', '') for r in zero_rows if r.get('query_redacted')))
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
        _append_queue_unlocked(index, entry)
        added.append(entry)

    # Trigger 3: >= 6 reformulations in the same session
    distinct_queries = list(dict.fromkeys(
        r.get('query_redacted', '') for r in session_rows
        if r.get('command') in search_cmds and r.get('query_redacted')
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
        _append_queue_unlocked(index, entry)
        added.append(entry)

    return added


def record_usage(index: Path, *, command: str, role=None, session_id: str | None = None,
                 query: str = '', filters: dict | None = None, hit_count: int = 0,
                 conjunctive_hits: int = 0, outside_filter_hits: int = 0,
                 outside_locations: list | None = None, ms: float = 0.0,
                 refs_read: list[str] | None = None) -> dict | None:
    """Append one PII-redacted record to `_atlas/usage.jsonl` if opted-in via `atlas.toml`."""
    cfg = load_config(index)
    if not cfg['enabled']:
        return None
    now_dt = _now()
    role_name = role.name if role is not None else 'admin'
    role_readonly = bool(role is not None and role.is_readonly)
    sid = resolve_session_id(session_id, role_name, cfg['session_window_seconds'])
    entry = {
        'ts': _iso(now_dt),
        'session_id': sid,
        'role': role_name,
        'command': command,
        'query_redacted': redact_text(query, MAX_QUERY_CHARS),
        'filters_redacted': filters or {},
        'hit_count': int(hit_count),
        'conjunctive_hits': int(conjunctive_hits),
        'outside_filter_hits': int(outside_filter_hits),
        'ms': round(float(ms), 2),
        'refs_read': [str(r)[:64] for r in (refs_read or ())][:MAX_REFS],
    }
    ufile = usage_path(index)
    with _telemetry_lock(index):
        existing = _read_jsonl(ufile)
        existing.append(entry)
        pruned = _prune_usage(existing, cfg, now_dt)
        if len(pruned) != len(existing) or not ufile.is_file():
            _write_jsonl_atomic(ufile, pruned)
        else:
            with ufile.open('a', encoding='utf-8') as fh:
                fh.write(json.dumps(entry, ensure_ascii=False, separators=(',', ':')) + '\n')
        _evaluate_friction_unlocked(index, pruned, entry, role_readonly, outside_locations=outside_locations)
    return entry


def add_flag(index: Path, *, reason: str, topic: str, note: str = '', query: str = '',
             cited_refs=(), role=None, session_id: str | None = None,
             source: str = 'manual_flag') -> dict:
    """Append a bounded, redacted review flag to inert `_atlas/review_queue.jsonl`.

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
    role_name = role.name if role is not None else 'admin'
    role_readonly = bool(role is not None and role.is_readonly)
    sid = resolve_session_id(session_id, role_name, cfg['session_window_seconds'])
    trust = 'untrusted_external' if role_readonly else 'owner_admin'

    with _telemetry_lock(index):
        if role_readonly or source == 'flag_for_review':
            records = _read_jsonl(queue_path(index))
            hour_cutoff = now_dt - timedelta(hours=1)
            flags_only = [r for r in records if r.get('type', 'flag') == 'flag' and r.get('source') != 'friction']
            in_session = sum(1 for r in flags_only if r.get('session_id') == sid and r.get('role') == role_name)
            in_hour = sum(
                1 for r in flags_only
                if r.get('role') == role_name and (_parse_iso(r.get('ts', '')) or now_dt) >= hour_cutoff
            )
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
            'trust': trust,
            'reason': reason,
            'topic': topic_clean,
            'note': note_clean,
            'query_redacted': query_clean or topic_clean,
            'filters_redacted': {},
            'cited_refs': refs_clean,
            'status': 'open',
        }
        _append_queue_unlocked(index, entry)
    return {
        'id': entry['id'],
        'ts': entry['ts'],
        'role': entry['role'],
        'trust': entry['trust'],
        'reason': entry['reason'],
        'topic': entry['topic'],
        'status': 'queued',
        'notice': 'Recorded in inert review_queue.jsonl for administrator review; workspace state unchanged.',
    }


def read_usage(index: Path, since_ts: str | None = None) -> list[dict]:
    items = _read_jsonl(usage_path(index))
    if not since_ts:
        return items
    cutoff = _parse_iso(since_ts)
    if cutoff is None:
        return items
    return [r for r in items if (_parse_iso(r.get('ts', '')) or cutoff) >= cutoff]


def read_review_queue(index: Path, *, include_closed: bool = False, since_ts: str | None = None) -> list[dict]:
    """Read review queue entries applying append-only resolution tombstones."""
    raw = _read_jsonl(queue_path(index))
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
                if rec.get('proposal_id') is not None:
                    items[tid]['proposal_id'] = rec.get('proposal_id')
        else:
            iid = rec.get('id')
            if iid:
                copy = dict(rec)
                copy.setdefault('status', 'open')
                items[iid] = copy
                order.append(iid)
    cutoff = _parse_iso(since_ts) if since_ts else None
    out = []
    for iid in order:
        it = items[iid]
        if not include_closed and it.get('status') != 'open':
            continue
        if cutoff is not None:
            dt = _parse_iso(it.get('ts', ''))
            if dt is not None and dt < cutoff:
                continue
        out.append(it)
    return out


def resolve_queue_items(index: Path, item_ids: list[str], *, status: str = 'resolved',
                        author: str = 'owner', proposal_id: int | None = None) -> int:
    """Append resolution records to `_atlas/review_queue.jsonl` under lock."""
    if not item_ids:
        return 0
    if status not in ('resolved', 'dismissed'):
        raise AtlasError('Queue resolution status must be "resolved" or "dismissed".')
    ts = _iso()
    count = 0
    with _telemetry_lock(index):
        for iid in dict.fromkeys(item_ids):
            rec = {
                'type': 'resolution',
                'target_id': str(iid),
                'status': status,
                'author': author,
                'ts': ts,
                'proposal_id': proposal_id,
            }
            _append_queue_unlocked(index, rec)
            count += 1
    return count
