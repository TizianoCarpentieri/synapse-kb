"""Consultation roles (`WORKSPACE/roles/<name>.toml`): engine-enforced visibility and exposure.

Roles are optional. When no role is active (`role is None`), workspaces behave
identically to single-owner admin mode. When a role is active (`--role NAME` on
CLI or `serve --role NAME` on MCP), the engine enforces:
- `permission` (`readonly` | `admin`): blocks every mutating operation in `readonly`.
- `[visibility]` (`include`, `exclude`, `exclude_tables`): POSIX globs over source
  paths; tables automatically inherit visibility from their `source_path`.
- `[exposure]` (`notes`, `precedents`, `readings`, `workspace_guides`, `allow_guides`,
  `events`): prevents side-channel leaks through derived layers, MCP resources and counts.
- `[guidance]` (`voice`, `rules_file`): role-specific persona/policy rules.
"""
from __future__ import annotations

from dataclasses import dataclass
import fnmatch
import hashlib
import json
from pathlib import Path, PurePosixPath
import posixpath
import re
import threading
import tomllib

from .common import AtlasError, clean, safe_child

ROLE_NAME_RE = re.compile(r'^[a-z][a-z0-9_-]{0,39}$')
STRUCTURAL_LINK_KINDS = frozenset({
    'eccezione_deroga',
    'prerequisito_vincolo',
    'biforcazione_caso',
    'ambito_applicazione',
    'sostituzione_versione',
})
INTERNAL_CANDIDATE_RE = re.compile(
    r'(?:^|/|_|-)(?:internal|intern[oaei]|servizio|operator[ei]?|staff|admin|bozz[ae]|drafts?|'
    r'privato|private|riservat[oaei]|confidential|ops|runbook|backoffice)(?:$|/|_|-|\.)',
    re.I,
)

PRESETS = {
    'external': {
        'permission': 'readonly',
        'description': 'External end-user consultation (read-only, isolated from internal docs and notes)',
        'visibility': {'include': ['**'], 'exclude': [], 'exclude_tables': []},
        'exposure': {
            'notes': False, 'precedents': False, 'readings': False, 'explicit_links': 'visible_only',
            'workspace_guides': False, 'allow_guides': [], 'events': False,
        },
    },
    'team': {
        'permission': 'readonly',
        'description': 'Internal team consultation (read-only, visible-only notes/precedents/readings and guides)',
        'visibility': {'include': ['**'], 'exclude': [], 'exclude_tables': []},
        'exposure': {
            'notes': 'visible_only', 'precedents': 'visible_only', 'readings': 'visible_only', 'explicit_links': 'visible_only',
            'workspace_guides': True, 'allow_guides': [], 'events': False,
        },
    },
    'admin': {
        'permission': 'admin',
        'description': 'Workspace administrator (full read/write access across collection)',
        'visibility': {'include': ['**'], 'exclude': [], 'exclude_tables': []},
        'exposure': {
            'notes': True, 'precedents': True, 'readings': True, 'explicit_links': True,
            'workspace_guides': True, 'allow_guides': [], 'events': True,
        },
    },
}


def _compile_posix_glob(pattern: str) -> re.Pattern:
    """Compile a POSIX path glob (`*` single segment, `**` recursive, `?` single non-slash)."""
    pat = pattern.replace('\\', '/').strip()
    if pat.startswith('./'):
        pat = pat[2:]
    pat = pat.lstrip('/')
    out = ['^']
    i, n = 0, len(pat)
    while i < n:
        ch = pat[i]
        if ch == '*':
            if i + 1 < n and pat[i + 1] == '*':
                # Handle `**/` and `/**` and bare `**`
                if i + 2 < n and pat[i + 2] == '/':
                    out.append('(?:.*/)?')
                    i += 3
                    continue
                out.append('.*')
                i += 2
                continue
            out.append('[^/]*')
        elif ch == '?':
            out.append('[^/]')
        elif ch == '/' and i + 3 == n and pat[i:] == '/**':
            out.append('(?:/.*)?')
            i += 3
            continue
        elif ch == '/' and i + 4 <= n and pat[i:i + 4] == '/**/':
            out.append('(?:/|/.+/)')
            i += 4
            continue
        else:
            out.append(re.escape(ch))
        i += 1
    out.append('$')
    return re.compile(''.join(out))


def match_glob(path: str, pattern: str) -> bool:
    """Match a collection-relative POSIX path against a role glob pattern."""
    norm_path = path.replace('\\', '/').strip().lstrip('/')
    if norm_path.startswith('./'):
        norm_path = norm_path[2:]
    pat = pattern.replace('\\', '/').strip()
    if pat.startswith('./'):
        pat = pat[2:]
    if not pat:
        return False
    if pat == '**':
        return True
    if '/' not in pat:
        # Segment/basename pattern (e.g. `_*`, `ops_notes.txt`, `*.tmp`)
        parts = PurePosixPath(norm_path).parts
        return fnmatch.fnmatchcase(norm_path, pat) or any(fnmatch.fnmatchcase(seg, pat) for seg in parts)
    return bool(_compile_posix_glob(pat).match(norm_path))


def roles_dir(index: Path) -> Path | None:
    index = Path(index)
    return (index.parent / 'roles') if (index.parent / 'atlas.toml').is_file() else None


def _validate_exposure_tri(val, field_name: str):
    if isinstance(val, bool) or val == 'visible_only':
        return val
    raise AtlasError(f'Invalid role [exposure].{field_name}: expected true, false, or "visible_only".')


@dataclass(frozen=True)
class Role:
    name: str
    preset: str
    permission: str
    description: str
    include: tuple[str, ...]
    exclude: tuple[str, ...]
    exclude_tables: tuple[str, ...]
    exposure: dict
    voice: str
    rules_file: str
    workspace: Path | None = None

    @property
    def is_readonly(self) -> bool:
        return self.permission == 'readonly'

    @property
    def is_admin(self) -> bool:
        return self.permission == 'admin'

    @property
    def allows_events(self) -> bool:
        return bool(self.exposure.get('events', False))

    def allows_path(self, source_path: str) -> bool:
        if not source_path:
            return True
        included = any(match_glob(source_path, pat) for pat in self.include)
        if not included:
            return False
        return not any(match_glob(source_path, pat) for pat in self.exclude)

    def allows_table(self, table_name: str, source_path: str) -> bool:
        if not self.allows_path(source_path):
            return False
        low = table_name.casefold()
        for pat in self.exclude_tables:
            if fnmatch.fnmatchcase(table_name, pat) or fnmatch.fnmatchcase(low, pat.casefold()):
                return False
        return True

    def allows_guide(self, scope: str) -> bool:
        norm = 'root' if scope in ('', '.', 'root') else scope.replace('\\', '/').strip('/')
        if self.exposure.get('workspace_guides', False):
            if norm == 'root':
                return True
            # A guide attached directly to an excluded file or excluded folder is hidden.
            return self.allows_path(norm) and not any(match_glob(norm + '/_', pat) for pat in self.exclude)
        allowed = self.exposure.get('allow_guides', ())
        return any(norm == ('root' if a in ('', '.', 'root') else a.replace('\\', '/').strip('/')) for a in allowed)

    def allows_note(self, note: dict) -> bool:
        key = 'precedents' if note.get('kind') == 'precedente' else 'notes'
        mode = self.exposure.get(key, False)
        if mode is False:
            return False
        if mode is True:
            return True
        # `visible_only`: 100% of explicit anchors AND history entries must be visible.
        refs = note.get('explicit_refs')
        if isinstance(refs, str):
            refs = json.loads(refs)
        if not isinstance(refs, dict):
            return False
        anchors = list(refs.get('sources') or ()) + list(refs.get('targets') or ())
        if not anchors:
            # Unanchored auto-notes have no provably bounded source set; require explicit `true`.
            return False
        for anchor in anchors:
            if not self.allows_path(anchor.get('path', '')):
                return False
            for hist in anchor.get('history') or ():
                if not self.allows_path(hist.get('path', '')):
                    return False
        return True

    def allows_reading_fact(self, anchors) -> bool:
        mode = self.exposure.get('readings', False)
        if mode is False:
            return False
        if mode is True:
            return True
        if isinstance(anchors, str):
            anchors = json.loads(anchors)
        if not anchors:
            return False
        return all(self.allows_path(a.get('path', '')) for a in anchors)

    def explicit_link_mode(self, note: dict, src_path: str, dst_path: str) -> str | None:
        """Exposure mode for a `manual_edges` link backed by `note` (Constraint R2).

        Returns `'full'` when the note itself is visible, `'sanitized'` when notes are
        hidden but a confirmed structural link between visible endpoints may be exposed
        with source-derived destination heading/excerpt only (never note title/body/id),
        or `None` when the link must stay hidden.
        """
        mode = self.exposure.get('explicit_links', 'visible_only')
        if mode is False:
            return None
        if not (self.allows_path(src_path) and self.allows_path(dst_path)):
            return None
        if self.allows_note(note):
            return 'full'
        if note.get('status') != 'confirmed' or note.get('kind') not in STRUCTURAL_LINK_KINDS:
            return None
        return 'sanitized'

    def visible_sids(self, db) -> set[int]:
        return {
            r['id'] for r in db.execute('SELECT id, path FROM sources')
            if self.allows_path(r['path'])
        }

    def visible_sql(self, db, alias: str = 's') -> tuple[str, list]:
        sids = sorted(self.visible_sids(db))
        if not sids:
            return '0', []
        return f'{alias}.id IN ({",".join("?" for _ in sids)})', sids

    def rules_path(self) -> Path | None:
        if self.workspace is None:
            return None
        rel = self.rules_file or f'roles/{self.name}.md'
        return safe_child(self.workspace, rel)

    def guidance_item(self, now=None) -> dict | None:
        from . import guides
        parts = []
        if self.voice:
            parts.append('Role voice: ' + self.voice)
        p = self.rules_path()
        if p is not None and p.is_file():
            body = guides.filter_active_alerts(p.read_text(encoding='utf-8-sig'), now=now)
            if body:
                parts.append(body)
        if not parts:
            return None
        text = '\n\n'.join(parts)
        return {
            'scope': f'role:{self.name}',
            'sha256': hashlib.sha256(text.encode('utf-8')).hexdigest(),
            'text': text[:6000],
            'truncated': len(text) > 6000,
        }

    def to_summary(self) -> dict:
        return {
            'name': self.name,
            'preset': self.preset,
            'permission': self.permission,
            'description': self.description,
            'visibility': {
                'include': list(self.include),
                'exclude': list(self.exclude),
                'exclude_tables': list(self.exclude_tables),
            },
            'exposure': dict(self.exposure),
            'guidance': {'voice': self.voice, 'rules_file': self.rules_file},
        }


def load_role(index: Path, name: str | None) -> Role | None:
    if not name:
        return None
    name = name.strip()
    if not ROLE_NAME_RE.fullmatch(name):
        raise AtlasError('Invalid role name: ' + name + '. Use lowercase letters, digits, - or _.')
    base = roles_dir(index)
    if base is None:
        raise AtlasError('Roles require a configured workspace (atlas.toml).')
    path = safe_child(base, name + '.toml')
    if not path.is_file():
        raise AtlasError('Unknown role: ' + name + '. List roles with `role list` or create with `role init`.')
    try:
        raw = tomllib.loads(path.read_text(encoding='utf-8-sig'))
    except tomllib.TOMLDecodeError as exc:
        raise AtlasError(f'Invalid role TOML ({path.name}): {exc}') from exc

    preset_name = raw.get('preset', 'external')
    if preset_name not in PRESETS:
        raise AtlasError(f'Unknown role preset "{preset_name}". Choose: external, team, admin.')
    preset = PRESETS[preset_name]

    permission = raw.get('permission', preset['permission'])
    if permission not in ('readonly', 'admin'):
        raise AtlasError('Role permission must be "readonly" or "admin".')

    vis_raw = raw.get('visibility') or {}
    include = tuple(vis_raw.get('include', preset['visibility']['include']))
    exclude = tuple(vis_raw.get('exclude', preset['visibility']['exclude']))
    exclude_tables = tuple(vis_raw.get('exclude_tables', preset['visibility']['exclude_tables']))
    if not include:
        include = ('**',)

    exp_raw = raw.get('exposure') or {}
    exposure = dict(preset['exposure'])
    for key in ('notes', 'precedents', 'readings', 'explicit_links'):
        if key in exp_raw:
            exposure[key] = _validate_exposure_tri(exp_raw[key], key)
    for key in ('workspace_guides', 'events'):
        if key in exp_raw:
            if not isinstance(exp_raw[key], bool):
                raise AtlasError(f'Role [exposure].{key} must be a boolean.')
            exposure[key] = exp_raw[key]
    if 'allow_guides' in exp_raw:
        if not isinstance(exp_raw['allow_guides'], list) or not all(isinstance(x, str) for x in exp_raw['allow_guides']):
            raise AtlasError('Role [exposure].allow_guides must be a list of scope strings.')
        exposure['allow_guides'] = list(exp_raw['allow_guides'])

    guid_raw = raw.get('guidance') or {}
    voice = str(guid_raw.get('voice', '') or '').strip()
    rules_file = str(guid_raw.get('rules_file', '') or '').strip()
    ws = Path(index).parent.resolve()
    if rules_file:
        safe_child(ws, rules_file)  # verify stays inside workspace

    return Role(
        name=raw.get('name', name),
        preset=preset_name,
        permission=permission,
        description=str(raw.get('description', preset['description']) or '').strip(),
        include=include,
        exclude=exclude,
        exclude_tables=exclude_tables,
        exposure=exposure,
        voice=voice,
        rules_file=rules_file,
        workspace=ws,
    )


class RoleReloader:
    """Hot-reload a bound `Role` via an `(mtime_ns, size)` cache on `roles/<name>.toml`.

    Keeps `role_name` immutable for the session, forbids any `readonly -> admin`
    escalation, and fails closed if the role file disappears or contains invalid TOML.
    """

    def __init__(self, index: Path, role_name: str | None):
        self._index = Path(index)
        self._file_role_name = role_name.strip() if role_name else None
        self._path: Path | None = None
        self._sig: tuple[int, int] | None = None
        self._role: Role | None = None
        self._initial_name: str | None = None
        self._locked_readonly = False
        self._lock = threading.Lock()
        if self._file_role_name:
            initial = load_role(self._index, self._file_role_name)
            base = roles_dir(self._index)
            if base is None or initial is None:
                raise AtlasError('Unknown role: ' + self._file_role_name)
            self._path = safe_child(base, self._file_role_name + '.toml')
            st = self._path.stat()
            self._sig = (st.st_mtime_ns, st.st_size)
            self._role = initial
            self._initial_name = initial.name
            self._locked_readonly = initial.is_readonly

    @property
    def role_name(self) -> str | None:
        return self._initial_name

    @property
    def file_role_name(self) -> str | None:
        return self._file_role_name

    @property
    def locked_readonly(self) -> bool:
        return self._locked_readonly

    def current(self) -> Role | None:
        if self._file_role_name is None or self._path is None:
            return None
        with self._lock:
            try:
                st = self._path.stat()
            except OSError as exc:
                raise AtlasError(f'Role configuration unavailable: {self._file_role_name}') from exc
            sig = (st.st_mtime_ns, st.st_size)
            if sig == self._sig and self._role is not None:
                return self._role
            reloaded = load_role(self._index, self._file_role_name)
            if reloaded is None:
                raise AtlasError(f'Role configuration unavailable: {self._file_role_name}')
            if self._locked_readonly and reloaded.is_admin:
                raise AtlasError(
                    f'Role reload refused: readonly session "{self._file_role_name}" cannot escalate to admin.'
                )
            if reloaded.name != self._initial_name:
                raise AtlasError(
                    f'Role reload refused: bound role name "{self._initial_name}" cannot change to "{reloaded.name}".'
                )
            self._role = reloaded
            self._sig = sig
            return self._role


def list_roles(index: Path) -> list[dict]:
    base = roles_dir(index)
    if base is None or not base.is_dir():
        return []
    out = []
    for path in sorted(base.glob('*.toml')):
        name = path.stem
        if not ROLE_NAME_RE.fullmatch(name):
            continue
        role = load_role(index, name)
        if role is not None:
            out.append(role.to_summary() | {'file': str(path)})
    return out


def _toml_str(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _toml_val(value) -> str:
    if isinstance(value, bool):
        return 'true' if value else 'false'
    if isinstance(value, list):
        return '[' + ', '.join(_toml_str(str(v)) for v in value) + ']'
    return _toml_str(str(value))


def init_role(index: Path, name: str, preset: str = 'external', *, permission: str | None = None,
              description: str | None = None, include=(), exclude=(), exclude_tables=(),
              allow_guides=(), voice: str = '', rules_text: str | None = None,
              author: str = 'owner', force: bool = False) -> dict:
    """Scaffold `WORKSPACE/roles/<name>.toml` from a preset with optional overrides."""
    from . import events
    from .index import connect

    name = (name or '').strip()
    if not ROLE_NAME_RE.fullmatch(name):
        raise AtlasError('Role name must match [a-z][a-z0-9_-]{0,39}: ' + name)
    if preset not in PRESETS:
        raise AtlasError('Unknown preset: ' + preset + '. Choose: external, team, admin.')
    author = (author or '').strip()
    if not author or author.casefold() == 'agent':
        raise AtlasError('Creating or changing a role is a human decision: pass --author NAME (not "agent").')
    base = roles_dir(index)
    if base is None:
        raise AtlasError('Roles require a configured workspace (atlas.toml).')
    base.mkdir(parents=True, exist_ok=True)
    target = safe_child(base, name + '.toml')
    if target.exists() and not force:
        raise AtlasError(f'Role already exists: {name}. Pass --force to overwrite.')

    pdef = PRESETS[preset]
    perm = permission or pdef['permission']
    if perm not in ('readonly', 'admin'):
        raise AtlasError('permission must be "readonly" or "admin".')
    desc = description if description is not None else pdef['description']
    inc = list(include) or list(pdef['visibility']['include'])
    exc = list(exclude) or list(pdef['visibility']['exclude'])
    exc_t = list(exclude_tables) or list(pdef['visibility']['exclude_tables'])
    exp = dict(pdef['exposure'])
    if allow_guides:
        exp['allow_guides'] = list(allow_guides)

    rules_rel = ''
    if rules_text is not None:
        rules_path = safe_child(base, name + '.md')
        rules_path.write_text(rules_text.strip() + '\n', encoding='utf-8')
        rules_rel = f'roles/{name}.md'

    lines = [
        f'name = {_toml_str(name)}',
        f'preset = {_toml_str(preset)}',
        f'permission = {_toml_str(perm)}',
        f'description = {_toml_str(desc)}',
        '',
        '[visibility]',
        f'include = {_toml_val(inc)}',
        f'exclude = {_toml_val(exc)}',
        f'exclude_tables = {_toml_val(exc_t)}',
        '',
        '[exposure]',
        f'notes = {_toml_val(exp["notes"])}',
        f'precedents = {_toml_val(exp["precedents"])}',
        f'readings = {_toml_val(exp["readings"])}',
        f'explicit_links = {_toml_val(exp["explicit_links"])}',
        f'workspace_guides = {_toml_val(exp["workspace_guides"])}',
        f'allow_guides = {_toml_val(exp["allow_guides"])}',
        f'events = {_toml_val(exp["events"])}',
        '',
        '[guidance]',
        f'voice = {_toml_str(voice)}',
        f'rules_file = {_toml_str(rules_rel)}',
        '',
    ]
    target.write_text('\n'.join(lines), encoding='utf-8')
    role = load_role(index, name)
    if (Path(index) / 'atlas.sqlite').is_file():
        with connect(index, write=True) as db:
            events.append(db, 'role_saved', {'role': name, 'preset': preset, 'permission': perm}, author)
            db.commit()
    return {'role': role.to_summary(), 'file': str(target)}


def preview_role(index: Path, name: str) -> dict:
    """Exact dry-run showing visible vs hidden sources, tables, joins, edges, guides and notes."""
    from . import guides, memory, tables
    from .index import connect

    role = load_role(index, name)
    with connect(index) as db:
        sources = [dict(r) for r in db.execute('SELECT id, path, status, words FROM sources ORDER BY path')]
        visible_src = [s for s in sources if role.allows_path(s['path'])]
        hidden_src = [s for s in sources if not role.allows_path(s['path'])]
        vis_ids = {s['id'] for s in visible_src}
        hid_ids = {s['id'] for s in hidden_src}

        # Count cross-boundary dependency edges (visible source -> hidden destination)
        blocked_edges = []
        if memory.exists(db) and vis_ids and hid_ids:
            rows = db.execute('''
                SELECT d.kind, d.anchor, s1.path AS src_path, n1.line AS src_line,
                       s2.path AS dst_path, n2.line AS dst_line, d.origin
                FROM dependencies d
                JOIN nodes n1 ON n1.id=d.src JOIN sources s1 ON s1.id=n1.sid
                JOIN nodes n2 ON n2.id=d.dst JOIN sources s2 ON s2.id=n2.sid
                ORDER BY d.score DESC
            ''').fetchall()
            for r in rows:
                if role.allows_path(r['src_path']) and not role.allows_path(r['dst_path']):
                    blocked_edges.append(dict(r))

    all_tables = tables.list_tables(index, full=True)
    vis_tables = [t for t in all_tables['tables'] if role.allows_table(t['name'], t['source_path'])]
    hid_tables = [t for t in all_tables['tables'] if not role.allows_table(t['name'], t['source_path'])]
    vis_tnames = {t['name'] for t in vis_tables}
    blocked_joins = [
        j for j in all_tables['joins']
        if (j['left_table'] in vis_tnames) != (j['right_table'] in vis_tnames)
    ]

    all_guides = guides.listing(index)
    vis_guides = [g['scope'] for g in all_guides if role.allows_guide(g['scope'])]
    hid_guides = [g['scope'] for g in all_guides if not role.allows_guide(g['scope'])]

    all_notes = memory.notes(index)
    vis_notes = [n['id'] for n in all_notes if n['active'] and role.allows_note(n)]
    hid_notes = [n['id'] for n in all_notes if n['active'] and not role.allows_note(n)]

    return {
        'role': role.to_summary(),
        'sources': {
            'visible_count': len(visible_src),
            'hidden_count': len(hidden_src),
            'visible': [s['path'] for s in visible_src],
            'hidden': [s['path'] for s in hidden_src],
        },
        'tables': {
            'visible_count': len(vis_tables),
            'hidden_count': len(hid_tables),
            'visible': [t['name'] for t in vis_tables],
            'hidden': [t['name'] for t in hid_tables],
            'blocked_joins': blocked_joins,
        },
        'blocked_cross_boundary_edges': {
            'count': len(blocked_edges),
            'samples': blocked_edges[:20],
        },
        'guides': {'visible': vis_guides, 'hidden': hid_guides},
        'notes': {'visible_ids': vis_notes, 'hidden_ids': hid_notes},
    }


def candidate_internal_sources(sources: list[dict], notices: list[dict] = ()) -> list[dict]:
    """Heuristic discovery of files that may belong behind an internal/admin role boundary."""
    by_path = {}
    for s in sources:
        p = s['path']
        if INTERNAL_CANDIDATE_RE.search(p):
            by_path[p] = {'path': p, 'reason': 'path/name matches internal/operator/draft pattern'}
    for n in notices:
        ex = (n.get('excerpt') or '').casefold()
        if any(k in ex for k in ('uso interno', 'internal', 'non divulgare', 'riservat', 'operator')):
            p = n['path']
            by_path.setdefault(p, {'path': p, 'reason': 'opening/closing notice mentions internal/restricted use'})
    return list(by_path.values())


def format_roles_list(items: list[dict]) -> str:
    if not items:
        return 'No roles configured in roles/. Workspace runs in single-owner admin mode.\n'
    lines = [f'# Roles ({len(items)})']
    for r in items:
        exc = ', '.join(r['visibility']['exclude']) or 'none'
        lines.append(
            f'- {r["name"]} ({r["preset"]}, {r["permission"]}): {r["description"]}\n'
            f'    exclude=[{exc}] · notes={r["exposure"]["notes"]} · guides={r["exposure"]["workspace_guides"]} · events={r["exposure"]["events"]}'
        )
    return '\n'.join(lines) + '\n'


def format_preview(data: dict) -> str:
    r = data['role']
    s = data['sources']
    t = data['tables']
    b = data['blocked_cross_boundary_edges']
    lines = [
        f'# Role preview: {r["name"]} ({r["preset"]} · {r["permission"]})',
        f'Sources: {s["visible_count"]} visible, {s["hidden_count"]} hidden',
    ]
    if s['visible']:
        lines.append('  visible: ' + ', '.join(s['visible'][:15]) + (f' (+{len(s["visible"]) - 15} more)' if len(s['visible']) > 15 else ''))
    if s['hidden']:
        lines.append('  hidden : ' + ', '.join(s['hidden'][:15]) + (f' (+{len(s["hidden"]) - 15} more)' if len(s['hidden']) > 15 else ''))
    lines.append(f'Tables: {t["visible_count"]} visible ({", ".join(t["visible"]) or "none"}), {t["hidden_count"]} hidden ({", ".join(t["hidden"]) or "none"})')
    if t['blocked_joins']:
        lines.append(f'Blocked table joins: {len(t["blocked_joins"])}')
    lines.append(f'Cross-boundary dependency edges blocked: {b["count"]}')
    for e in b['samples'][:5]:
        lines.append(f'  blocked: {e["src_path"]}:{e["src_line"]} -[{e["kind"]}/{e["anchor"]}]-> {e["dst_path"]}:{e["dst_line"]}')
    lines.append(f'Guides: {len(data["guides"]["visible"])} visible, {len(data["guides"]["hidden"])} hidden')
    lines.append(f'Active notes/precedents: {len(data["notes"]["visible_ids"])} visible, {len(data["notes"]["hidden_ids"])} hidden')
    lines.append(f'\nVerify live: python atlas.py consult "TEST QUESTION" --role {r["name"]}')
    return '\n'.join(lines) + '\n'
