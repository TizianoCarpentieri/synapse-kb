"""Controlled lexical and semantic bridges (`bridges` + `bridges_fts`, `_atlas/bridges.json`).

A bridge maps user vocabulary (synonyms, symptoms, paraphrases, jargon) to an
authoritative corpus target (`terms`, `path`, `section`, or `table_filter`).

Invariants (docs/CONTRACT.md & docs/DESIGN_V05.md):
- Bridges are a proposing layer: every expanded candidate is labelled
  `via: bridge #<id>` and never replaces reading the source.
- Exact conjunctive hits from the user's original query are never starved.
- Only `confirmed` bridges whose target satisfies the active role's
  `[visibility]` are applied at runtime.
- Confirming a bridge requires a named human (`--author NAME`, never `agent`).
- Revocation is monotone (`revoked` wins on import and cannot be un-revoked).
- During `update`, a `confirmed` bridge moves to `review` only when its
  structural target disappears (file removed, heading renamed/gone, or table
  column/filter value absent), surviving routine typo edits and price loads.
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import sqlite3
import unicodedata

from .common import ACCOUNTED_STATES, AtlasError, clean, json_text, query_words, stem_prefix
from .index import connect, reference

BRIDGE_SCHEMA = """
CREATE TABLE IF NOT EXISTS bridges (
 id INTEGER PRIMARY KEY AUTOINCREMENT,
 uid TEXT UNIQUE NOT NULL,
 phrases TEXT NOT NULL,
 target_kind TEXT NOT NULL,
 target_spec TEXT NOT NULL,
 role TEXT NOT NULL DEFAULT '*',
 rationale TEXT NOT NULL DEFAULT '',
 author TEXT NOT NULL,
 status TEXT NOT NULL,
 created_at TEXT NOT NULL
);
CREATE VIRTUAL TABLE IF NOT EXISTS bridges_fts USING fts5(
 phrases, rationale, tokenize='unicode61 remove_diacritics 2'
);
"""

TARGET_KINDS = ('terms', 'path', 'section', 'table_filter')
STATUSES = ('proposed', 'confirmed', 'review', 'revoked')
STATUS_RANK = {'proposed': 0, 'review': 1, 'confirmed': 2, 'revoked': 3}
MAX_PHRASES = 50
MAX_PHRASES_CHARS = 2000
MAX_RATIONALE_CHARS = 2000


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def _norm_expr(text: str) -> str:
    """Fold case, strip diacritics, and normalize word tokens for whole-expression matching."""
    folded = unicodedata.normalize('NFKD', (text or '').casefold())
    stripped = ''.join(c for c in folded if not unicodedata.combining(c))
    toks = re.findall(r'[^\W_]+', stripped, re.UNICODE)
    return ' '.join(toks)


def normalize_phrases(phrases) -> tuple[str, list[str]]:
    """Return canonical pipe-separated phrases string and list of cleaned phrases."""
    if isinstance(phrases, str):
        raw_items = phrases.split('|')
    else:
        raw_items = [str(p) for p in phrases]
    cleaned = []
    seen_norm = set()
    for item in raw_items:
        p = re.sub(r'\s+', ' ', item.replace('|', ' ')).strip()
        if not p:
            continue
        norm = _norm_expr(p)
        if not norm:
            continue
        if norm not in seen_norm:
            seen_norm.add(norm)
            cleaned.append(p)
    if not cleaned:
        raise AtlasError('Bridge requires at least one non-empty phrase (pipe-separated for multiples).')
    if len(cleaned) > MAX_PHRASES:
        raise AtlasError(f'Bridge accepts at most {MAX_PHRASES} phrases.')
    joined = '|'.join(cleaned)
    if len(joined) > MAX_PHRASES_CHARS:
        raise AtlasError(f'Bridge phrases exceed {MAX_PHRASES_CHARS} characters.')
    return joined, cleaned


def _normalize_rel_path(raw: str) -> str:
    p = (raw or '').replace('\\', '/').strip().strip('/')
    if p.startswith('./'):
        p = p[2:]
    parts = PurePosixPath(p).parts if p else ()
    if not p or any(part in ('..', '.') for part in parts) or PurePosixPath(p).is_absolute():
        raise AtlasError('Invalid relative path in bridge target: ' + str(raw))
    return '/'.join(parts)


def parse_table_filter(spec: str) -> tuple[str, list[tuple[str, str]]]:
    """Parse `TABLE:COL=VAL` or `TABLE:COL1=VAL1&COL2=VAL2`."""
    raw = (spec or '').strip()
    if ':' not in raw:
        raise AtlasError('table_filter target must use TABLE:COL=VAL (or TABLE:COL1=VAL1&COL2=VAL2): ' + raw)
    tname, rest = raw.split(':', 1)
    tname = tname.strip()
    if not tname or not rest.strip():
        raise AtlasError('table_filter target requires table name and at least one COL=VAL filter: ' + raw)
    pairs = []
    for part in rest.split('&'):
        part = part.strip()
        if not part:
            continue
        if '=' not in part:
            raise AtlasError('table_filter condition must be COL=VAL: ' + part)
        col, val = part.split('=', 1)
        col, val = col.strip(), val.strip()
        if not col or not val:
            raise AtlasError('table_filter COL and VAL must be non-empty: ' + part)
        pairs.append((col, val))
    if not pairs:
        raise AtlasError('table_filter target requires at least one COL=VAL filter: ' + raw)
    return tname, pairs


def parse_section_spec(spec: str) -> tuple[str, str]:
    """Parse `rel/path.md#Heading Title`."""
    raw = (spec or '').strip()
    if '#' not in raw:
        raise AtlasError('section target must use PATH#HEADING: ' + raw)
    path_part, heading_part = raw.split('#', 1)
    rel = _normalize_rel_path(path_part)
    heading = re.sub(r'\s+', ' ', heading_part).strip()
    if not heading:
        raise AtlasError('section target heading must not be empty: ' + raw)
    return rel, heading


def normalize_target(db, index: Path, target_kind: str, target_spec: str, *, validate: bool = True) -> str:
    """Validate and canonicalize a bridge target specification."""
    if target_kind not in TARGET_KINDS:
        raise AtlasError('Invalid target_kind: ' + str(target_kind) + '. Choose: ' + ', '.join(TARGET_KINDS))
    spec = (target_spec or '').strip()
    if not spec:
        raise AtlasError('Bridge target_spec must not be empty.')
    if target_kind == 'terms':
        spec = re.sub(r'\s+', ' ', spec)
        if len(spec) > 500 or not query_words(spec):
            raise AtlasError('terms target must contain searchable terms (<= 500 chars).')
        return spec
    if target_kind == 'path':
        rel = _normalize_rel_path(spec)
        if validate:
            ok, reason = check_target(db, index, 'path', rel)
            if not ok:
                raise AtlasError('Bridge path target not found in index: ' + rel + ' (' + reason + ')')
        return rel
    if target_kind == 'section':
        rel, heading = parse_section_spec(spec)
        canon = f'{rel}#{heading}'
        if validate:
            ok, reason = check_target(db, index, 'section', canon)
            if not ok:
                raise AtlasError('Bridge section target not found in index: ' + canon + ' (' + reason + ')')
        return canon
    if target_kind == 'table_filter':
        tname, pairs = parse_table_filter(spec)
        if validate:
            ok, reason, canon = _check_table_filter(index, tname, pairs)
            if not ok:
                raise AtlasError('Bridge table_filter target invalid: ' + spec + ' (' + reason + ')')
            return canon
        return f'{tname}:' + '&'.join(f'{c}={v}' for c, v in pairs)
    raise AtlasError('Unsupported target_kind: ' + str(target_kind))


def _check_table_filter(index: Path, tname: str, pairs: list[tuple[str, str]]) -> tuple[bool, str, str]:
    from . import tables
    if not tables.has_tables(index):
        return False, 'tables.sqlite absent', f'{tname}:' + '&'.join(f'{c}={v}' for c, v in pairs)
    with tables.connect_tables(index) as tdb:
        tm = tdb.execute('SELECT * FROM tables_catalog WHERE name=?', (tname,)).fetchone()
        if tm is None:
            tm = tdb.execute('SELECT * FROM tables_catalog WHERE lower(name)=lower(?)', (tname,)).fetchone()
        if tm is None:
            return False, f'table "{tname}" not found', f'{tname}:' + '&'.join(f'{c}={v}' for c, v in pairs)
        cols = [dict(r) for r in tdb.execute('SELECT * FROM table_columns WHERE table_name=? ORDER BY ord', (tm['name'],))]
        by_name = {c['col_name'].casefold(): c['col_name'] for c in cols}
        by_orig = {c['original_name'].casefold(): c['col_name'] for c in cols}
        resolved_pairs = []
        clauses, params = [], []
        for col, val in pairs:
            key = col.casefold()
            cname = by_name.get(key) or by_orig.get(key)
            if not cname:
                return False, f'column "{col}" not found in table "{tm["name"]}"', f'{tm["name"]}:' + '&'.join(f'{c}={v}' for c, v in pairs)
            resolved_pairs.append((cname, val))
            clauses.append(f'LOWER(TRIM("{cname}")) = LOWER(TRIM(?))')
            params.append(val)
        canon = f'{tm["name"]}:' + '&'.join(f'{c}={v}' for c, v in resolved_pairs)
        row = tdb.execute(
            f'SELECT 1 FROM "{tm["data_table"]}" WHERE ' + ' AND '.join(clauses) + ' LIMIT 1',
            params,
        ).fetchone()
        if row is None:
            return False, f'no rows match filter in table "{tm["name"]}"', canon
        return True, 'ok', canon


def check_target(db, index: Path, target_kind: str, target_spec: str) -> tuple[bool, str]:
    """Check whether a bridge's structural target still exists in the current index."""
    if target_kind == 'terms':
        return (bool(query_words(target_spec)), 'ok' if query_words(target_spec) else 'no searchable terms')
    if target_kind == 'path':
        src = db.execute('SELECT status FROM sources WHERE path=?', (target_spec,)).fetchone()
        if src is not None:
            if src['status'] in ACCOUNTED_STATES:
                return True, 'ok'
            return False, f'source status is {src["status"]}'
        drow = db.execute('SELECT 1 FROM dirs WHERE path=?', (target_spec,)).fetchone()
        if drow is not None:
            has_child = db.execute(
                'SELECT 1 FROM sources WHERE path LIKE ? AND status IN ("ok","vuoto","tabular","skipped_twin") LIMIT 1',
                (target_spec + '/%',),
            ).fetchone()
            return (True, 'ok') if has_child else (False, 'directory has no active sources')
        return False, 'path no longer in collection'
    if target_kind == 'section':
        try:
            rel, heading = parse_section_spec(target_spec)
        except AtlasError as exc:
            return False, str(exc)
        src = db.execute('SELECT id, status FROM sources WHERE path=?', (rel,)).fetchone()
        if src is None or src['status'] not in ('ok', 'vuoto'):
            return False, 'source removed or not extracted'
        norm_h = _norm_expr(heading)
        rows = db.execute('SELECT id, title, crumbs FROM nodes WHERE sid=? AND kind="heading"', (src['id'],)).fetchall()
        for r in rows:
            if _norm_expr(r['title']) == norm_h:
                return True, 'ok'
            crumbs = json.loads(r['crumbs'] or '[]')
            if crumbs and _norm_expr(crumbs[-1]) == norm_h:
                return True, 'ok'
        return False, f'heading "{heading}" not found in {rel}'
    if target_kind == 'table_filter':
        try:
            tname, pairs = parse_table_filter(target_spec)
        except AtlasError as exc:
            return False, str(exc)
        ok, reason, _ = _check_table_filter(index, tname, pairs)
        return ok, reason
    return False, 'unknown target_kind'


def bridge_uid(phrases_str: str, target_kind: str, target_spec: str, role: str) -> str:
    """Content-addressed UID stable across workspaces."""
    norm_phrases = sorted({_norm_expr(p) for p in phrases_str.split('|') if _norm_expr(p)})
    payload = json_text([norm_phrases, target_kind, target_spec.strip(), (role or '*').strip()])
    return hashlib.sha256(payload.encode('utf-8')).hexdigest()[:32]


def exists(db) -> bool:
    return bool(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='bridges'").fetchone())


def ensure_schema(db):
    """Create `bridges` and `bridges_fts` if missing. Call outside a transaction."""
    db.executescript(BRIDGE_SCHEMA)
    db.commit()


def _sync_fts_row(db, bridge_id: int, phrases: str, rationale: str):
    db.execute('DELETE FROM bridges_fts WHERE rowid=?', (bridge_id,))
    # Index both original pipe-split text and diacritic-stripped normalized tokens.
    plain = ' '.join(p.strip() for p in phrases.split('|') if p.strip())
    norm = ' '.join(_norm_expr(p) for p in phrases.split('|') if p.strip())
    db.execute('INSERT INTO bridges_fts(rowid, phrases, rationale) VALUES(?,?,?)',
               (bridge_id, plain + '\n' + norm, rationale or ''))


def _validate_role_scope(index: Path, role_scope: str) -> str:
    r = (role_scope or '*').strip()
    if not r or r == '*':
        return '*'
    from . import roles
    if not roles.ROLE_NAME_RE.fullmatch(r):
        raise AtlasError('Invalid role scope for bridge: ' + r + '. Use "*" or a valid role name.')
    return r


def _require_human_author(author: str, action: str) -> str:
    a = (author or '').strip()
    if not a or a.casefold() == 'agent':
        raise AtlasError(f'{action} is a human decision: pass --author NAME (not "agent").')
    return a


def add_bridge(index: Path, phrases, target_kind: str, target_spec: str, *, role_scope: str = '*',
               rationale: str = '', author: str = 'agent', status: str = 'proposed') -> dict:
    """Create a lexical/semantic bridge (`proposed` by default; `confirmed` requires human `--author`)."""
    from . import events
    phrases_str, phrase_list = normalize_phrases(phrases)
    role_scope = _validate_role_scope(index, role_scope)
    rationale = (rationale or '').strip()
    if len(rationale) > MAX_RATIONALE_CHARS:
        raise AtlasError(f'Bridge rationale exceeds {MAX_RATIONALE_CHARS} characters.')
    if status not in ('proposed', 'confirmed'):
        raise AtlasError('New bridge status must be "proposed" or "confirmed".')
    author = (author or '').strip()
    if not author:
        raise AtlasError('Author must not be empty.')
    if status == 'confirmed':
        author = _require_human_author(author, 'Confirming a bridge')
    if not (index / 'atlas.sqlite').is_file():
        raise AtlasError('Build the index before adding a bridge.')

    with connect(index, write=True) as db:
        ensure_schema(db)
        db.execute('BEGIN IMMEDIATE')
        canon_target = normalize_target(db, index, target_kind, target_spec, validate=True)
        uid = bridge_uid(phrases_str, target_kind, canon_target, role_scope)
        existing = db.execute('SELECT * FROM bridges WHERE uid=?', (uid,)).fetchone()
        if existing is not None:
            if existing['status'] == 'revoked':
                raise AtlasError(f'Bridge #{existing["id"]} with the same mapping was revoked and cannot be re-enabled (monotone revocation).')
            if status == 'confirmed' and existing['status'] != 'confirmed':
                db.execute('UPDATE bridges SET status="confirmed", author=?, rationale=? WHERE id=?',
                           (author, rationale or existing['rationale'], existing['id']))
                _sync_fts_row(db, existing['id'], existing['phrases'], rationale or existing['rationale'])
                events.append(db, 'bridge_confirmed', {'bridge_id': existing['id'], 'uid': uid}, author)
                bid = existing['id']
            else:
                bid = existing['id']
                status = existing['status']
        else:
            created = _now()
            cur = db.execute(
                'INSERT INTO bridges(uid,phrases,target_kind,target_spec,role,rationale,author,status,created_at) '
                'VALUES(?,?,?,?,?,?,?,?,?)',
                (uid, phrases_str, target_kind, canon_target, role_scope, rationale, author, status, created),
            )
            bid = cur.lastrowid
            _sync_fts_row(db, bid, phrases_str, rationale)
            events.append(db, 'bridge_added', {
                'bridge_id': bid, 'uid': uid, 'target_kind': target_kind,
                'target_spec': canon_target, 'role': role_scope, 'status': status,
            }, author)
        row = dict(db.execute('SELECT * FROM bridges WHERE id=?', (bid,)).fetchone())
    backup(index)
    return row | {'phrase_list': phrase_list}


def confirm_bridge(index: Path, bridge_id: int, author: str) -> dict:
    """Confirm a `proposed` or `review` bridge after verifying its target exists."""
    from . import events
    author = _require_human_author(author, 'Confirming a bridge')
    with connect(index, write=True) as db:
        ensure_schema(db)
        db.execute('BEGIN IMMEDIATE')
        row = db.execute('SELECT * FROM bridges WHERE id=?', (bridge_id,)).fetchone()
        if row is None:
            raise AtlasError('Bridge not found: ' + str(bridge_id))
        if row['status'] == 'revoked':
            raise AtlasError(f'Bridge #{bridge_id} is revoked and cannot be re-confirmed (monotone revocation).')
        ok, reason = check_target(db, index, row['target_kind'], row['target_spec'])
        if not ok:
            raise AtlasError(f'Cannot confirm bridge #{bridge_id}: structural target invalid ({reason}).')
        db.execute('UPDATE bridges SET status="confirmed", author=? WHERE id=?', (author, bridge_id))
        events.append(db, 'bridge_confirmed', {'bridge_id': bridge_id, 'uid': row['uid']}, author)
        updated = dict(db.execute('SELECT * FROM bridges WHERE id=?', (bridge_id,)).fetchone())
    backup(index)
    return updated


def revoke_bridge(index: Path, bridge_id: int, author: str = 'owner') -> dict:
    """Monotonely revoke a bridge. It stays stored and will never match again."""
    from . import events
    author = (author or '').strip()
    if not author:
        raise AtlasError('Author must not be empty.')
    with connect(index, write=True) as db:
        ensure_schema(db)
        db.execute('BEGIN IMMEDIATE')
        row = db.execute('SELECT * FROM bridges WHERE id=?', (bridge_id,)).fetchone()
        if row is None:
            raise AtlasError('Bridge not found: ' + str(bridge_id))
        db.execute('UPDATE bridges SET status="revoked" WHERE id=?', (bridge_id,))
        events.append(db, 'bridge_revoked', {'bridge_id': bridge_id, 'uid': row['uid']}, author)
    backup(index)
    return {'bridge_id': bridge_id, 'uid': row['uid'], 'status': 'revoked'}


def list_bridges(index: Path, bridge_id: int | None = None, *, status: str | None = None,
                 role_scope: str | None = None) -> list[dict]:
    with connect(index) as db:
        if not exists(db):
            if bridge_id is not None:
                raise AtlasError('Bridge not found: ' + str(bridge_id))
            return []
        clauses, params = [], []
        if bridge_id is not None:
            clauses.append('id=?')
            params.append(bridge_id)
        if status is not None:
            clauses.append('status=?')
            params.append(status)
        if role_scope is not None:
            clauses.append('role=?')
            params.append(role_scope)
        where = (' WHERE ' + ' AND '.join(clauses)) if clauses else ''
        rows = [dict(r) for r in db.execute(f'SELECT * FROM bridges{where} ORDER BY id', params).fetchall()]
        if bridge_id is not None and not rows:
            raise AtlasError('Bridge not found: ' + str(bridge_id))
        return rows


def backup(index: Path) -> Path:
    records = list_bridges(index)
    target = Path(index) / 'bridges.json'
    tmp = target.with_suffix('.json.tmp')
    payload = {'schema': 'synapse-kb-bridges-1', 'bridges': records}
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    tmp.replace(target)
    return target


def import_bridges(index: Path, file_path: Path, author: str = 'owner', keep_status: bool = False) -> dict:
    """Merge bridges exported in `_atlas/bridges.json` (`uid` content-addressed, monotone `revoked` wins)."""
    from . import events
    raw = json.loads(Path(file_path).read_text(encoding='utf-8-sig'))
    if raw.get('schema') != 'synapse-kb-bridges-1' or not isinstance(raw.get('bridges'), list):
        raise AtlasError('Unrecognized bridges backup format (expected schema synapse-kb-bridges-1).')
    if keep_status:
        author = _require_human_author(author, 'Importing confirmed bridges with --keep-status')
    added, updated, unchanged = 0, 0, 0
    with connect(index, write=True) as db:
        ensure_schema(db)
        db.execute('BEGIN IMMEDIATE')
        for item in raw['bridges']:
            phrases_str, _ = normalize_phrases(item['phrases'])
            tk = item['target_kind']
            tspec = item['target_spec']
            rscope = _validate_role_scope(index, item.get('role', '*'))
            uid = item.get('uid') or bridge_uid(phrases_str, tk, tspec, rscope)
            incoming_status = item.get('status', 'proposed')
            if incoming_status not in STATUSES:
                incoming_status = 'proposed'
            if incoming_status == 'confirmed' and not keep_status:
                incoming_status = 'proposed'
            cur = db.execute('SELECT * FROM bridges WHERE uid=?', (uid,)).fetchone()
            if cur is None:
                cur_exec = db.execute(
                    'INSERT INTO bridges(uid,phrases,target_kind,target_spec,role,rationale,author,status,created_at) '
                    'VALUES(?,?,?,?,?,?,?,?,?)',
                    (uid, phrases_str, tk, tspec, rscope, item.get('rationale', ''),
                     item.get('author', author), incoming_status, item.get('created_at', _now())),
                )
                _sync_fts_row(db, cur_exec.lastrowid, phrases_str, item.get('rationale', ''))
                added += 1
            else:
                # Monotone revocation: `revoked` always wins over any non-revoked status.
                if cur['status'] == 'revoked':
                    unchanged += 1
                    continue
                if incoming_status == 'revoked':
                    db.execute('UPDATE bridges SET status="revoked" WHERE id=?', (cur['id'],))
                    updated += 1
                elif STATUS_RANK.get(incoming_status, 0) > STATUS_RANK.get(cur['status'], 0):
                    ok, _ = check_target(db, index, tk, tspec)
                    new_st = incoming_status if (incoming_status != 'confirmed' or ok) else 'review'
                    db.execute('UPDATE bridges SET status=? WHERE id=?', (new_st, cur['id']))
                    updated += 1
                else:
                    unchanged += 1
        events.append(db, 'bridge_imported', {'added': added, 'updated': updated, 'unchanged': unchanged}, author)
    backup(index)
    return {'added': added, 'updated': updated, 'unchanged': unchanged}


def reconcile_bridges(index: Path) -> dict:
    """Structural change tracking run during `update`.

    Marks a `confirmed` bridge `review` ONLY when its structural target no longer
    exists (path removed, heading renamed/gone, or table column/filter value
    absent). Survives routine prose typo edits and daily price loads.
    """
    from . import events
    if not (Path(index) / 'atlas.sqlite').is_file():
        return {'checked': 0, 'ok': 0, 'marked_review': []}
    with connect(index, write=True) as db:
        if not exists(db):
            return {'checked': 0, 'ok': 0, 'marked_review': []}
        rows = db.execute('SELECT * FROM bridges WHERE status="confirmed" ORDER BY id').fetchall()
        if not rows:
            return {'checked': 0, 'ok': 0, 'marked_review': []}
        marked = []
        ok_count = 0
        db.execute('BEGIN IMMEDIATE')
        for row in rows:
            valid, reason = check_target(db, index, row['target_kind'], row['target_spec'])
            if valid:
                ok_count += 1
            else:
                db.execute('UPDATE bridges SET status="review" WHERE id=?', (row['id'],))
                info = {
                    'bridge_id': row['id'], 'uid': row['uid'],
                    'target_kind': row['target_kind'], 'target_spec': row['target_spec'],
                    'reason': reason,
                }
                marked.append(info)
                events.append(db, 'bridge_review_needed', info, 'engine')
        db.commit()
    if marked or rows:
        backup(index)
    return {'checked': len(rows), 'ok': ok_count, 'marked_review': marked}


# --- Runtime matching & visibility-checked expansion -------------------------

def bridge_allowed_for_role(db, index: Path, bridge: dict, role) -> bool:
    """Verify bridge role scope and target visibility under the active `role`."""
    b_role = (bridge.get('role') or '*').strip()
    if role is None:
        if b_role != '*':
            return False
        return True
    if b_role != '*' and b_role != role.name:
        return False
    tk = bridge['target_kind']
    spec = bridge['target_spec']
    if tk == 'terms':
        return True
    if tk == 'path':
        src = db.execute('SELECT path FROM sources WHERE path=?', (spec,)).fetchone()
        if src is not None:
            return role.allows_path(src['path'])
        # Folder path: excluded if folder matches exclude or has zero visible sources
        from .roles import match_glob
        if any(match_glob(spec + '/_', pat) for pat in role.exclude):
            return False
        vis_child = [
            r['path'] for r in db.execute('SELECT path FROM sources WHERE path LIKE ?', (spec + '/%',))
            if role.allows_path(r['path'])
        ]
        return bool(vis_child)
    if tk == 'section':
        try:
            rel, _ = parse_section_spec(spec)
        except AtlasError:
            return False
        return role.allows_path(rel)
    if tk == 'table_filter':
        try:
            tname, _ = parse_table_filter(spec)
        except AtlasError:
            return False
        from . import tables
        if not tables.has_tables(index):
            return False
        with tables.connect_tables(index) as tdb:
            tm = tdb.execute('SELECT name, source_path FROM tables_catalog WHERE lower(name)=lower(?)', (tname,)).fetchone()
            if tm is None:
                return False
            return role.allows_table(tm['name'], tm['source_path'])
    return False


def match_query(index: Path, query: str, role=None, *, db=None) -> list[dict]:
    """Return confirmed, role-visible bridges matching whole expressions in `query`."""
    q_norm = _norm_expr(query)
    if not q_norm:
        return []
    q_padded = ' ' + q_norm + ' '
    tokens = list(dict.fromkeys(q_norm.split()))
    if not tokens:
        return []

    def _run(conn):
        if not exists(conn):
            return []
        has_any = conn.execute('SELECT 1 FROM bridges WHERE status="confirmed" LIMIT 1').fetchone()
        if not has_any:
            return []
        fts_expr = ' OR '.join('"' + t.replace('"', '""') + '"' for t in tokens[:32])
        if role is None:
            role_clause, role_params = 'b.role = "*"', []
        else:
            role_clause, role_params = 'b.role IN ("*", ?)', [role.name]
        try:
            cands = conn.execute(
                f'SELECT b.* FROM bridges_fts f JOIN bridges b ON b.id = f.rowid '
                f'WHERE bridges_fts MATCH ? AND b.status = "confirmed" AND {role_clause} '
                f'ORDER BY b.id',
                [fts_expr, *role_params],
            ).fetchall()
        except sqlite3.OperationalError:
            cands = conn.execute(
                f'SELECT * FROM bridges b WHERE b.status = "confirmed" AND {role_clause} ORDER BY b.id',
                role_params,
            ).fetchall()
        matched = []
        for row in cands:
            b = dict(row)
            hit_phrases = []
            for p in b['phrases'].split('|'):
                p_norm = _norm_expr(p)
                if p_norm and (' ' + p_norm + ' ') in q_padded:
                    hit_phrases.append(p.strip())
            if not hit_phrases:
                continue
            if not bridge_allowed_for_role(conn, index, b, role):
                continue
            b['matched_phrases'] = hit_phrases
            b['via'] = f'bridge #{b["id"]}'
            matched.append(b)
        return matched

    if db is not None:
        return _run(db)
    with connect(index) as conn:
        return _run(conn)


def expand_prose_candidates(db, index: Path, matched_bridges: list[dict],
                            scope_extra: str, scope_params: list,
                            vis_extra: str, vis_params: list,
                            limit_per_bridge: int = 4) -> list[tuple[sqlite3.Row, str]]:
    """Expand matched `terms`, `path`, and `section` bridges into visibility-checked passage rows."""
    extra = scope_extra + vis_extra
    params = scope_params + vis_params
    joined = ' JOIN nodes n ON n.id=search.rowid' if extra else ''
    out = []
    seen = set()

    for b in matched_bridges:
        tk = b['target_kind']
        spec = b['target_spec']
        via = b['via']
        rows = []
        if tk == 'terms':
            toks = query_words(spec)
            if not toks:
                continue
            quoted = ['"' + t.replace('"', '""') + '"' for t in toks]
            variants = ['"' + stem_prefix(t) + '"*' if len(t) >= 4 and t.isascii() and t.isalpha() else q
                        for t, q in zip(toks, quoted)]
            for parts in (quoted, variants):
                expr = ' AND '.join(parts)
                top = (f'SELECT search.rowid id, bm25(search,3.0,1.0) score FROM search{joined} '
                       f'WHERE search MATCH ?{extra} ORDER BY score, search.rowid LIMIT ?')
                found = db.execute(
                    'SELECT n.*, s.path, top.score FROM (' + top + ') top '
                    'JOIN nodes n ON n.id=top.id JOIN sources s ON s.id=n.sid ORDER BY top.score, n.id',
                    [expr, *params, limit_per_bridge * 3],
                ).fetchall()
                if found:
                    rows = list(found)
                    break
        elif tk == 'path':
            rows = db.execute(
                f'SELECT n.*, s.path, 0.0 score FROM nodes n JOIN sources s ON s.id=n.sid '
                f'WHERE n.kind="passage" AND (s.path=? OR s.path LIKE ?){extra} '
                f'ORDER BY s.path, n.start LIMIT ?',
                [spec, spec + '/%', *params, limit_per_bridge],
            ).fetchall()
        elif tk == 'section':
            try:
                rel, heading = parse_section_spec(spec)
            except AtlasError:
                continue
            src = db.execute('SELECT id FROM sources WHERE path=? AND status IN ("ok","vuoto")', (rel,)).fetchone()
            if src is None:
                continue
            norm_h = _norm_expr(heading)
            hnode = None
            for cand in db.execute('SELECT * FROM nodes WHERE sid=? AND kind="heading" ORDER BY start', (src['id'],)):
                crumbs = json.loads(cand['crumbs'] or '[]')
                if _norm_expr(cand['title']) == norm_h or (crumbs and _norm_expr(crumbs[-1]) == norm_h):
                    hnode = cand
                    break
            if hnode is None:
                continue
            rows = db.execute(
                f'SELECT n.*, s.path, 0.0 score FROM nodes n JOIN sources s ON s.id=n.sid '
                f'WHERE n.kind="passage" AND n.sid=? AND n.start>=? AND n.start<?{extra} '
                f'ORDER BY n.start LIMIT ?',
                [src['id'], hnode['start'], hnode['end'], *params, limit_per_bridge],
            ).fetchall()
        for r in rows[:limit_per_bridge]:
            if r['id'] not in seen:
                seen.add(r['id'])
                out.append((r, via))
    return out


# --- Lint & dry-run diagnostics (v0.6 S4.2) ----------------------------------

def _has_is_snapshot(db) -> bool:
    return any(r[1] == 'is_snapshot' for r in db.execute('PRAGMA table_info(sources)').fetchall())


def _dry_run_target(db, index: Path, target_kind: str, target_spec: str, has_snap: bool) -> tuple[int, list[str]]:
    """Return `(hit_count, sample_paths)` for a bridge target without modifying state."""
    live_where = "n.kind='passage' AND s.status IN ('ok','vuoto')" + (' AND s.is_snapshot=0' if has_snap else '')
    if target_kind == 'terms':
        toks = query_words(target_spec)
        if not toks:
            return 0, []
        quoted = ['"' + t.replace('"', '""') + '"' for t in toks]
        variants = ['"' + stem_prefix(t) + '"*' if len(t) >= 4 and t.isascii() and t.isalpha() else q
                    for t, q in zip(toks, quoted)]
        for parts in (quoted, variants):
            expr = ' AND '.join(parts)
            try:
                cnt = db.execute(
                    f'SELECT COUNT(*) FROM search JOIN nodes n ON n.id=search.rowid '
                    f'JOIN sources s ON s.id=n.sid WHERE search MATCH ? AND {live_where}',
                    (expr,),
                ).fetchone()[0]
            except sqlite3.OperationalError:
                cnt = 0
            if cnt > 0:
                samples = [
                    r[0] for r in db.execute(
                        f'SELECT DISTINCT s.path FROM search JOIN nodes n ON n.id=search.rowid '
                        f'JOIN sources s ON s.id=n.sid WHERE search MATCH ? AND {live_where} '
                        f'ORDER BY s.path LIMIT 3',
                        (expr,),
                    ).fetchall()
                ]
                return int(cnt), samples
        return 0, []
    if target_kind == 'path':
        cnt = db.execute(
            "SELECT COUNT(*) FROM nodes n JOIN sources s ON s.id=n.sid "
            "WHERE n.kind='passage' AND s.status IN ('ok','vuoto') AND (s.path=? OR s.path LIKE ?)",
            (target_spec, target_spec + '/%'),
        ).fetchone()[0]
        if cnt > 0:
            samples = [
                r[0] for r in db.execute(
                    "SELECT DISTINCT s.path FROM nodes n JOIN sources s ON s.id=n.sid "
                    "WHERE n.kind='passage' AND s.status IN ('ok','vuoto') AND (s.path=? OR s.path LIKE ?) "
                    "ORDER BY s.path LIMIT 3",
                    (target_spec, target_spec + '/%'),
                ).fetchall()
            ]
            return int(cnt), samples
        from . import tables
        if tables.has_tables(index):
            with tables.connect_tables(index) as tdb:
                trows = tdb.execute(
                    'SELECT source_path, row_count FROM tables_catalog WHERE source_path=? OR source_path LIKE ?',
                    (target_spec, target_spec + '/%'),
                ).fetchall()
                if trows:
                    return int(sum(int(r['row_count'] or 0) for r in trows)), sorted({r['source_path'] for r in trows})[:3]
        return 0, []
    if target_kind == 'section':
        try:
            rel, heading = parse_section_spec(target_spec)
        except AtlasError:
            return 0, []
        src = db.execute('SELECT id FROM sources WHERE path=? AND status IN ("ok","vuoto")', (rel,)).fetchone()
        if src is None:
            return 0, []
        norm_h = _norm_expr(heading)
        hnode = None
        for cand in db.execute('SELECT * FROM nodes WHERE sid=? AND kind="heading" ORDER BY start', (src['id'],)):
            crumbs = json.loads(cand['crumbs'] or '[]')
            if _norm_expr(cand['title']) == norm_h or (crumbs and _norm_expr(crumbs[-1]) == norm_h):
                hnode = cand
                break
        if hnode is None:
            return 0, []
        cnt = db.execute(
            'SELECT COUNT(*) FROM nodes WHERE kind="passage" AND sid=? AND start>=? AND start<?',
            (src['id'], hnode['start'], hnode['end']),
        ).fetchone()[0]
        return int(cnt), [rel] if cnt > 0 else []
    if target_kind == 'table_filter':
        try:
            tname, pairs = parse_table_filter(target_spec)
        except AtlasError:
            return 0, []
        from . import tables
        if not tables.has_tables(index):
            return 0, []
        with tables.connect_tables(index) as tdb:
            tm = tdb.execute('SELECT * FROM tables_catalog WHERE lower(name)=lower(?)', (tname,)).fetchone()
            if tm is None:
                return 0, []
            cols = [dict(r) for r in tdb.execute('SELECT col_name, original_name FROM table_columns WHERE table_name=?', (tm['name'],))]
            by_name = {c['col_name'].casefold(): c['col_name'] for c in cols}
            by_orig = {c['original_name'].casefold(): c['col_name'] for c in cols}
            clauses, params = [], []
            for col, val in pairs:
                cname = by_name.get(col.casefold()) or by_orig.get(col.casefold())
                if not cname:
                    return 0, []
                clauses.append(f'LOWER(TRIM("{cname}")) = LOWER(TRIM(?))')
                params.append(val)
            cnt = tdb.execute(
                f'SELECT COUNT(*) FROM "{tm["data_table"]}" WHERE ' + ' AND '.join(clauses),
                params,
            ).fetchone()[0]
            return int(cnt), [tm['source_path']] if cnt > 0 else []
    return 0, []


def lint_bridges(index: Path, bridge_id: int | None = None, *, status: str | None = None,
                 role_scope: str | None = None, df_threshold: float = 0.05) -> dict:
    """Audit bridges for high-df single-word triggers, per-role phrase collisions, and dry-run target hits."""
    index = Path(index)
    with connect(index) as db:
        if not exists(db):
            return {
                'total_live_passages': 0,
                'df_threshold': df_threshold,
                'checked': 0,
                'warnings_total': 0,
                'collisions': [],
                'bridges': [],
            }
        has_snap = _has_is_snapshot(db)
        live_where = "n.kind='passage' AND s.status IN ('ok','vuoto')" + (' AND s.is_snapshot=0' if has_snap else '')
        total_live = int(db.execute(
            f'SELECT COUNT(*) FROM nodes n JOIN sources s ON s.id=n.sid WHERE {live_where}'
        ).fetchone()[0])

        active_all = [
            dict(r) for r in db.execute(
                "SELECT * FROM bridges WHERE status != 'revoked' ORDER BY id"
            ).fetchall()
        ]
        # Build normalized phrase collision index across all non-revoked bridges.
        by_phrase: dict[str, list[dict]] = {}
        for b in active_all:
            for p in b['phrases'].split('|'):
                pn = _norm_expr(p)
                if pn:
                    by_phrase.setdefault(pn, []).append(b)

        collisions_by_id: dict[int, list[dict]] = {}
        collisions_top: list[dict] = []
        for pn, group in sorted(by_phrase.items()):
            if len(group) < 2:
                continue
            for i in range(len(group)):
                for j in range(i + 1, len(group)):
                    a, b = group[i], group[j]
                    ra, rb = a['role'], b['role']
                    if ra == rb or ra == '*' or rb == '*':
                        eff_role = ra if ra == rb else (rb if ra == '*' else ra)
                        col_info = {
                            'phrase_norm': pn,
                            'bridge_ids': [a['id'], b['id']],
                            'roles': [ra, rb],
                            'effective_role': eff_role,
                        }
                        collisions_top.append(col_info)
                        collisions_by_id.setdefault(a['id'], []).append({
                            'kind': 'phrase_collision',
                            'phrase_norm': pn,
                            'colliding_bridge_id': b['id'],
                            'roles': [ra, rb],
                            'message': (
                                f'Normalized phrase "{pn}" collides with bridge #{b["id"]} '
                                f'(roles {ra} / {rb}).'
                            ),
                        })
                        collisions_by_id.setdefault(b['id'], []).append({
                            'kind': 'phrase_collision',
                            'phrase_norm': pn,
                            'colliding_bridge_id': a['id'],
                            'roles': [rb, ra],
                            'message': (
                                f'Normalized phrase "{pn}" collides with bridge #{a["id"]} '
                                f'(roles {rb} / {ra}).'
                            ),
                        })

        # Select bridges to report on
        if bridge_id is not None:
            selected = [dict(r) for r in db.execute('SELECT * FROM bridges WHERE id=?', (bridge_id,)).fetchall()]
            if not selected:
                raise AtlasError('Bridge not found: ' + str(bridge_id))
        else:
            selected = [b for b in active_all]
            if status is not None:
                selected = [dict(r) for r in db.execute('SELECT * FROM bridges WHERE status=? ORDER BY id', (status,)).fetchall()]
            if role_scope is not None:
                selected = [b for b in selected if b['role'] == role_scope]

        word_df_cache: dict[str, int] = {}

        def _word_df(word: str) -> int:
            if word in word_df_cache:
                return word_df_cache[word]
            expr = '"' + word.replace('"', '""') + '"'
            try:
                cnt = int(db.execute(
                    f'SELECT COUNT(*) FROM search JOIN nodes n ON n.id=search.rowid '
                    f'JOIN sources s ON s.id=n.sid WHERE search MATCH ? AND {live_where}',
                    (expr,),
                ).fetchone()[0])
            except sqlite3.OperationalError:
                cnt = 0
            word_df_cache[word] = cnt
            return cnt

        items = []
        warnings_total = 0
        for b in selected:
            warns = []
            # 1. High-df single-word trigger check
            for p in b['phrases'].split('|'):
                pn = _norm_expr(p)
                toks = pn.split()
                if len(toks) == 1 and total_live > 0:
                    df = _word_df(toks[0])
                    ratio = df / total_live
                    if ratio > df_threshold:
                        warns.append({
                            'kind': 'high_df_single_word',
                            'phrase': p.strip(),
                            'word': toks[0],
                            'df': df,
                            'total_live_passages': total_live,
                            'df_ratio': round(ratio, 4),
                            'message': (
                                f'Single-word trigger "{p.strip()}" matches {df}/{total_live} live passages '
                                f'({ratio * 100:.1f}% > {df_threshold * 100:.0f}% threshold); prefer a multi-word phrase.'
                            ),
                        })
            # 2. Phrase collisions in overlapping roles
            for cw in collisions_by_id.get(b['id'], ()):
                warns.append(cw)
            # 3. Structural validity & target dry-run hit count
            valid, reason = check_target(db, index, b['target_kind'], b['target_spec'])
            dry_hits, dry_samples = _dry_run_target(db, index, b['target_kind'], b['target_spec'], has_snap)
            if not valid:
                warns.append({
                    'kind': 'invalid_target',
                    'message': f'Structural target invalid: {reason}.',
                })
            elif dry_hits == 0:
                warns.append({
                    'kind': 'zero_dry_run_hits',
                    'message': f'Target ({b["target_kind"]}:{b["target_spec"]}) currently matches 0 live hits.',
                })
            warnings_total += len(warns)
            items.append({
                'id': b['id'],
                'status': b['status'],
                'role': b['role'],
                'phrases': b['phrases'],
                'target_kind': b['target_kind'],
                'target_spec': b['target_spec'],
                'target_valid': valid,
                'target_reason': reason,
                'dry_run_hits': dry_hits,
                'dry_run_samples': dry_samples,
                'warnings': warns,
            })

    selected_ids = {it['id'] for it in items}
    scoped_collisions = [c for c in collisions_top if any(bid in selected_ids for bid in c['bridge_ids'])]
    return {
        'total_live_passages': total_live,
        'df_threshold': df_threshold,
        'checked': len(items),
        'warnings_total': warnings_total,
        'collisions': scoped_collisions,
        'bridges': items,
    }


def format_lint(data: dict) -> str:
    if not data['bridges']:
        return 'No bridges to lint.\n'
    lines = [
        f'# Bridge Lint ({data["checked"]} checked · {data["warnings_total"]} warning(s) · '
        f'{data["total_live_passages"]} live passages, df>{data["df_threshold"] * 100:.0f}%)',
    ]
    for it in data['bridges']:
        tag = 'OK' if not it['warnings'] else f'{len(it["warnings"])} WARNING(S)'
        sample_str = (' · samples: ' + ', '.join(it['dry_run_samples'])) if it['dry_run_samples'] else ''
        lines.append(
            f'- #{it["id"]} [{it["status"]} · {tag}] role={it["role"]} '
            f'({it["target_kind"]} -> {it["target_spec"]}) · dry_run_hits={it["dry_run_hits"]}{sample_str}'
        )
        lines.append(f'    phrases: {it["phrases"]}')
        for w in it['warnings']:
            lines.append(f'    ! [{w["kind"]}] {w["message"]}')
    return '\n'.join(lines) + '\n'


# --- CLI formatters ----------------------------------------------------------

def format_bridges(items: list[dict]) -> str:
    if not items:
        return 'No bridges recorded.\n'
    lines = [f'# Bridges ({len(items)})']
    for b in items:
        lines.append(
            f'- #{b["id"]} [{b["status"]}] role={b["role"]} ({b["target_kind"]} -> {b["target_spec"]})\n'
            f'    phrases: {b["phrases"]}\n'
            f'    author: {b["author"]} · {b["created_at"]}'
            + (f' · {clean(b["rationale"], 120)}' if b.get('rationale') else '')
        )
    return '\n'.join(lines) + '\n'
