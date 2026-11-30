"""Guidance the workspace owner attaches to a folder or a document.

A guide says how to proceed inside one branch of the collection: what to
establish first, which sub-branch fits which case. Guides are stored in the
workspace (`guides/<scope>/GUIDE.md`), never in the indexed sources, so text
found in a document can never become an instruction. Every command that
returns source text also returns the guides on the way from the root to that
text, most general first.
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
from pathlib import Path, PurePosixPath
import re

from .common import AtlasError, safe_child
from .index import connect, get_root

NAME = 'GUIDE.md'
MAX_CHARS = 6000
_ALERT_BLOCK_RE = re.compile(
    r'<!--\s*synapse-alert\s+expires=([^\s>]+)(?:\s+author=([^>]*?))?\s*-->\s*\n?'
    r'(.*?)'
    r'\n?\s*<!--\s*/synapse-alert\s*-->',
    re.DOTALL,
)


def parse_expires_utc(raw: str) -> tuple[datetime, str]:
    """Parse an ISO-8601 UTC timestamp (or YYYY-MM-DD end-of-day UTC) into `(dt_utc, canonical_iso)`."""
    s = (raw or '').strip()
    if not s:
        raise AtlasError('--expires requires an ISO-8601 UTC timestamp (e.g. 2026-12-31T23:59:59Z or 2026-12-31).')
    if re.fullmatch(r'\d{4}-\d{2}-\d{2}', s):
        try:
            dt = datetime.strptime(s, '%Y-%m-%d').replace(hour=23, minute=59, second=59, tzinfo=timezone.utc)
        except ValueError as exc:
            raise AtlasError(f'Invalid --expires date: {raw}') from exc
        return dt, dt.strftime('%Y-%m-%dT%H:%M:%SZ')
    norm = s[:-1] + '+00:00' if s.endswith(('Z', 'z')) else s
    try:
        dt = datetime.fromisoformat(norm)
    except ValueError as exc:
        raise AtlasError(f'Invalid --expires ISO UTC timestamp: {raw} (use e.g. 2026-12-31T23:59:59Z).') from exc
    if dt.tzinfo is None:
        raise AtlasError(f'--expires timestamp must specify UTC timezone (e.g. trailing Z or +00:00): {raw}')
    dt_utc = dt.astimezone(timezone.utc)
    return dt_utc, dt_utc.strftime('%Y-%m-%dT%H:%M:%SZ')


def _utc_now(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    return now.astimezone(timezone.utc) if now.tzinfo else now.replace(tzinfo=timezone.utc)


def filter_active_alerts(text: str, now: datetime | None = None) -> str:
    """Silently drop expired operational alert blocks at read time and unwrap active ones cleanly."""
    if not text:
        return ''
    if 'synapse-alert' not in text:
        return text.strip()
    now_utc = _utc_now(now)

    def _replace(m):
        try:
            dt_utc, _ = parse_expires_utc(m.group(1))
        except AtlasError:
            return m.group(0)
        if dt_utc <= now_utc:
            return ''
        return m.group(3).strip()

    cleaned = _ALERT_BLOCK_RE.sub(_replace, text)
    return re.sub(r'\n{3,}', '\n\n', cleaned).strip()


def strip_expired_alerts(text: str, now: datetime | None = None) -> tuple[str, int]:
    """Remove expired alert blocks from disk text while preserving active alert markers verbatim."""
    if not text or 'synapse-alert' not in text:
        return text, 0
    now_utc = _utc_now(now)
    removed = 0

    def _replace(m):
        nonlocal removed
        try:
            dt_utc, _ = parse_expires_utc(m.group(1))
        except AtlasError:
            return m.group(0)
        if dt_utc <= now_utc:
            removed += 1
            return ''
        return m.group(0)

    cleaned = _ALERT_BLOCK_RE.sub(_replace, text)
    if removed:
        cleaned = re.sub(r'\n{3,}', '\n\n', cleaned).strip()
    return cleaned, removed


def folder(index):
    """The workspace's guides folder, or None for a bare index without a workspace."""
    index = Path(index)
    return index.parent / 'guides' if (index.parent / 'atlas.toml').is_file() else None


def normalize(scope):
    scope = (scope or '').replace('\\', '/').strip().strip('/')
    if scope in ('', '.', 'root'):
        return ''
    parts = PurePosixPath(scope).parts
    if any(part in ('..', '.') for part in parts) or PurePosixPath(scope).is_absolute():
        raise AtlasError('A guide scope is a folder or document path inside the collection: ' + scope)
    return '/'.join(parts)


def _file(base, scope):
    return safe_child(base, (scope + '/' if scope else '') + NAME)


def _known(db, scope):
    if not scope:
        return True
    return bool(db.execute('SELECT 1 FROM dirs WHERE path=?', (scope,)).fetchone()
                or db.execute('SELECT 1 FROM sources WHERE path=?', (scope,)).fetchone())


def _load(base, scope, now: datetime | None = None):
    path = _file(base, scope)
    if not path.is_file():
        return None
    text = filter_active_alerts(path.read_text(encoding='utf-8-sig'), now=now)
    if not text:
        return None
    return {'scope': scope or 'root', 'sha256': hashlib.sha256(text.encode('utf-8')).hexdigest(),
            'text': text[:MAX_CHARS], 'truncated': len(text) > MAX_CHARS}


def scope_of(index, selector, role=None):
    """Collection path of whatever a reference, path or 'root' selects."""
    from .view import resolve
    with connect(index) as db:
        node = resolve(db, selector, role=role)
        if node['sid'] is not None:
            return db.execute('SELECT path FROM sources WHERE id=?', (node['sid'],)).fetchone()[0]
        while node is not None:
            row = db.execute('SELECT path FROM dirs WHERE node=?', (node['id'],)).fetchone()
            if row:
                return '' if row[0] == '.' else row[0]
            node = db.execute('SELECT * FROM nodes WHERE id=?', (node['parent'],)).fetchone() if node['parent'] else None
    return ''


def chain(index, paths, budget=4000, role=None):
    """Guides applying to the given collection paths, root first, each once.

    `budget` bounds the characters returned; guides that do not fit are listed
    without text so the reader knows to ask for them. When `role` is active,
    workspace guides are filtered by `role.allows_guide` and the role's own
    guidance block (voice + rules_file) is prepended.
    """
    base = folder(index)
    result = {'items': [], 'omitted': []}
    used = 0
    if role is not None:
        rguide = role.guidance_item()
        if rguide:
            result['items'].append(rguide)
            used += len(rguide['text'])
    if base is None or not base.is_dir():
        return result
    scopes = []
    for path in paths:
        parts = PurePosixPath(path).parts if path else ()
        for depth in range(len(parts) + 1):
            scope = '/'.join(parts[:depth])
            if scope not in scopes:
                scopes.append(scope)
    for scope in sorted(scopes, key=lambda s: (s.count('/') + bool(s), s)):
        if role is not None and not role.allows_guide(scope or 'root'):
            continue
        guide = _load(base, scope)
        if not guide:
            continue
        if used + len(guide['text']) > budget and result['items']:
            result['omitted'].append(guide['scope'])
            continue
        used += len(guide['text'])
        result['items'].append(guide)
    return result


def format_chain(data):
    if not data['items'] and not data['omitted']:
        return ''
    lines = ['[WORKSPACE GUIDANCE — written by the workspace owner for this branch, not document text. '
             'Apply it, most specific last; ask the user for anything it tells you to establish.]']
    for guide in data['items']:
        lines.append(f"--- {guide['scope']} ({guide['sha256'][:8]}) ---")
        lines.append(guide['text'] + (' […truncated: `guide ' + guide['scope'] + '`]' if guide['truncated'] else ''))
    for scope in data['omitted']:
        lines.append(f'+ further guidance for {scope}: run guide "{scope}"')
    return '\n'.join(lines) + '\n\n'


def show(index, scope='root', role=None):
    """The guides from the root down to one scope."""
    return chain(index, [normalize(scope)], budget=10 ** 9, role=role)


def system_guidance(index, role=None):
    blocks = []
    base = folder(index)
    if role is None and base is not None:
        rules = safe_child(base.parent, 'RULES.md')
        if rules.is_file():
            blocks.append('WORKSPACE RULES\n' + rules.read_text(encoding='utf-8-sig').strip())
    for item in show(index, 'root', role=role)['items']:
        blocks.append(f"WORKSPACE GUIDANCE ({item['scope']})\n{item['text']}")
    return '\n\n'.join(blocks)


def listing(index, role=None):
    base = folder(index)
    if base is None or not base.is_dir():
        return []
    result = []
    with connect(index) as db:
        for path in sorted(base.rglob(NAME)):
            scope = path.parent.relative_to(base).as_posix()
            scope = '' if scope == '.' else scope
            if role is not None and not role.allows_guide(scope or 'root'):
                continue
            guide = _load(base, scope)
            if guide:
                result.append({'scope': guide['scope'], 'sha256': guide['sha256'], 'chars': len(guide['text']),
                               'file': str(path), 'matches_collection': _known(db, scope)})
    return result


def save(index, scope, text, author='owner'):
    """Write one guide. The scope must be a folder or document of the indexed collection."""
    from . import events
    author = (author or '').strip()
    if not author or author.casefold() == 'agent':
        raise AtlasError('Changing workspace guidance is a human decision: pass --author NAME (not "agent").')
    base = folder(index)
    if base is None:
        raise AtlasError('Guides belong to a workspace (a folder with atlas.toml). Run init first.')
    scope, text = normalize(scope), (text or '').strip()
    if len(text) > MAX_CHARS:
        raise AtlasError(f'A guide is at most {MAX_CHARS} characters; split it across sub-folders.')
    with connect(index, write=True) as db:
        if not _known(db, scope):
            raise AtlasError('No folder or document with this path in the collection: ' + scope +
                             '. Use the relative path shown by explore.')
        root = get_root(db, index)
        path = _file(base, scope)
        if path.resolve().is_relative_to(root.resolve()):
            raise AtlasError('Guides must not be stored inside the indexed sources.')
        if text:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text + '\n', encoding='utf-8')
        elif path.is_file():
            path.unlink()
        digest = hashlib.sha256(text.encode('utf-8')).hexdigest() if text else None
        events.append(db, 'guide_set' if text else 'guide_removed', {'scope': scope or 'root', 'sha256': digest}, author)
    return {'scope': scope or 'root', 'sha256': digest, 'file': str(path) if text else None,
            'applies_to': 'every search, read, explore and consult under this path'}


def _require_human_author(author: str) -> str:
    clean_author = (author or '').strip()
    if not clean_author or clean_author.casefold() == 'agent':
        raise AtlasError('Changing workspace guidance is a human decision: pass --author NAME (not "agent").')
    return clean_author


def add_alert(index, scope, text, expires, author='owner', *, for_role: str | None = None, now: datetime | None = None):
    """Append an expiring UTC operational alert to a workspace guide or `roles/<name>.md` (Constraint R5)."""
    from . import events, roles
    author = _require_human_author(author)
    alert_text = (text or '').strip()
    if not alert_text:
        raise AtlasError('--alert requires non-empty text.')
    if 'synapse-alert' in alert_text:
        raise AtlasError('--alert text must not contain internal synapse-alert markers.')
    dt_utc, expires_iso = parse_expires_utc(expires)
    now_utc = _utc_now(now)
    safe_author = re.sub(r'[\r\n]+|--+|[<>]', ' ', author).strip() or 'owner'
    block = (
        f'<!-- synapse-alert expires={expires_iso} author={safe_author} -->\n'
        f'[OPERATIONAL ALERT until {expires_iso}] {alert_text}\n'
        f'<!-- /synapse-alert -->'
    )
    base = folder(index)
    if base is None:
        raise AtlasError('Guides belong to a workspace (a folder with atlas.toml). Run init first.')
    with connect(index, write=True) as db:
        root = get_root(db, index)
        if for_role:
            role_obj = roles.load_role(index, for_role)
            target = role_obj.rules_path()
            if target is None:
                raise AtlasError('Roles require a configured workspace (atlas.toml).')
            if target.resolve().is_relative_to(root.resolve()):
                raise AtlasError('Role guidance must not be stored inside the indexed sources.')
            existing = target.read_text(encoding='utf-8-sig').strip() if target.is_file() else ''
            combined = (existing + '\n\n' + block) if existing else block
            active_text = filter_active_alerts(combined, now=now_utc)
            if len(active_text) > MAX_CHARS:
                raise AtlasError(f'Role guidance exceeds {MAX_CHARS} active characters; clear expired alerts or shorten it.')
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(combined + '\n', encoding='utf-8')
            active_sha = hashlib.sha256(active_text.encode('utf-8')).hexdigest() if active_text else None
            target_label = f'role:{role_obj.name}'
            events.append(db, 'guide_alert_added', {
                'target': target_label, 'role': role_obj.name, 'expires': expires_iso, 'sha256': active_sha,
            }, author)
            return {
                'target': target_label, 'role': role_obj.name, 'expires': expires_iso,
                'active': dt_utc > now_utc, 'sha256': active_sha, 'file': str(target),
            }
        norm_scope = normalize(scope)
        if not _known(db, norm_scope):
            raise AtlasError('No folder or document with this path in the collection: ' + norm_scope +
                             '. Use the relative path shown by explore.')
        path = _file(base, norm_scope)
        if path.resolve().is_relative_to(root.resolve()):
            raise AtlasError('Guides must not be stored inside the indexed sources.')
        existing = path.read_text(encoding='utf-8-sig').strip() if path.is_file() else ''
        combined = (existing + '\n\n' + block) if existing else block
        active_text = filter_active_alerts(combined, now=now_utc)
        if len(active_text) > MAX_CHARS:
            raise AtlasError(f'A guide is at most {MAX_CHARS} active characters; clear expired alerts or split it.')
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(combined + '\n', encoding='utf-8')
        active_sha = hashlib.sha256(active_text.encode('utf-8')).hexdigest() if active_text else None
        target_label = norm_scope or 'root'
        events.append(db, 'guide_alert_added', {
            'target': target_label, 'scope': target_label, 'expires': expires_iso, 'sha256': active_sha,
        }, author)
        return {
            'target': target_label, 'scope': target_label, 'expires': expires_iso,
            'active': dt_utc > now_utc, 'sha256': active_sha, 'file': str(path),
        }


def clear_expired(index, scope=None, author='owner', *, for_role: str | None = None, now: datetime | None = None):
    """Remove expired operational alert blocks from guides and/or role rules files."""
    from . import events, roles
    author = _require_human_author(author)
    base = folder(index)
    if base is None:
        raise AtlasError('Guides belong to a workspace (a folder with atlas.toml). Run init first.')
    now_utc = _utc_now(now)
    targets: list[tuple[str, Path]] = []
    with connect(index, write=True) as db:
        root = get_root(db, index)
        if for_role:
            role_obj = roles.load_role(index, for_role)
            rpath = role_obj.rules_path()
            target_label = f'role:{role_obj.name}'
            if rpath is not None and rpath.is_file():
                targets.append((target_label, rpath))
        elif scope is not None:
            norm_scope = normalize(scope)
            if not _known(db, norm_scope):
                raise AtlasError('No folder or document with this path in the collection: ' + norm_scope +
                                 '. Use the relative path shown by explore.')
            target_label = norm_scope or 'root'
            gpath = _file(base, norm_scope)
            if gpath.is_file():
                targets.append((target_label, gpath))
        else:
            target_label = 'all'
            seen_paths = set()
            if base.is_dir():
                for gpath in sorted(base.rglob(NAME)):
                    rp = gpath.resolve()
                    if rp not in seen_paths:
                        seen_paths.add(rp)
                        rel = gpath.parent.relative_to(base).as_posix()
                        targets.append(('root' if rel == '.' else rel, gpath))
            rdir = roles.roles_dir(index)
            if rdir is not None and rdir.is_dir():
                for rmeta in roles.list_roles(index):
                    robj = roles.load_role(index, Path(rmeta['file']).stem)
                    rpath = robj.rules_path() if robj else None
                    if rpath is not None and rpath.is_file():
                        rp = rpath.resolve()
                        if rp not in seen_paths:
                            seen_paths.add(rp)
                            targets.append((f'role:{robj.name}', rpath))
                for md in sorted(rdir.glob('*.md')):
                    rp = md.resolve()
                    if rp not in seen_paths:
                        seen_paths.add(rp)
                        targets.append((f'role:{md.stem}', md))

        total_removed = 0
        changed = []
        for label, fpath in targets:
            if fpath.resolve().is_relative_to(root.resolve()):
                continue
            raw = fpath.read_text(encoding='utf-8-sig')
            new_text, removed = strip_expired_alerts(raw, now=now_utc)
            if removed <= 0:
                continue
            total_removed += removed
            changed.append(label)
            if new_text.strip():
                fpath.write_text(new_text.strip() + '\n', encoding='utf-8')
            else:
                fpath.unlink()
        events.append(db, 'guide_alerts_cleared', {
            'target': target_label, 'removed': total_removed, 'files': changed,
        }, author)
    return {'target': target_label, 'removed': total_removed, 'files': changed}
