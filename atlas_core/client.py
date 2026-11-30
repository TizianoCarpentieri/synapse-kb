"""In-process Python client for custom LLM, voice (STT -> LLM -> TTS), and backend harnesses.

Binds immutably to a workspace (and optional consultation role + session ID),
running directly against SQLite snapshots in-process with zero subprocess cold
start and zero network calls. Exposes tool JSON schemas matching the MCP server
so any custom LLM harness (OpenAI, Anthropic, Gemini, local vLLM/Ollama) can
dispatch tool calls directly with `client.call_tool(name, arguments)`.
"""
from __future__ import annotations

from pathlib import Path
import sqlite3
import time
import uuid

from . import consult as consult_mod
from . import guides, memory, overview, roles, tables, telemetry, view
from .common import AtlasError
from .mcp_server import ADMIN_ONLY_TOOLS, READONLY_EXTRA_TOOLS, TOOLSETS, TOOLS, normalize_toolset
from .workspace import load_workspace


class SynapseClient:
    """Fast in-process consultation boundary for custom agent and voice harnesses."""

    def __init__(self, workspace: str | Path, *, role: str | None = None,
                 session_id: str | None = None, index: str | Path | None = None,
                 toolset: str = 'full', model: str | None = None,
                 log_telemetry: bool = True):
        if index is not None:
            self.workspace = Path(workspace).resolve() if workspace else None
            self.index = Path(index).resolve()
        else:
            ws_path, _, _ = load_workspace(workspace)
            self.workspace = ws_path
            self.index = ws_path / '_atlas'
        if not (self.index / 'atlas.sqlite').is_file():
            raise AtlasError('Index missing. Run init or update first.')
        self._role_reloader = roles.RoleReloader(self.index, role)
        self.toolset = normalize_toolset(toolset)
        self.model = telemetry.resolve_model(model)
        self._log_telemetry = bool(log_telemetry)
        self.session_id = session_id or ('py-' + uuid.uuid4().hex[:12])

    @property
    def role(self) -> roles.Role | None:
        return self._role_reloader.current()

    @property
    def role_name(self) -> str | None:
        return self._role_reloader.role_name

    @property
    def is_readonly(self) -> bool:
        if self._role_reloader.locked_readonly:
            return True
        cur = self.role
        return bool(cur is not None and cur.is_readonly)

    def system_guidance(self) -> str:
        """Return root + role guidance text suitable for a harness system prompt."""
        return guides.system_guidance(self.index, self.role)

    def _log(self, *, role=None, **kwargs):
        if not self._log_telemetry:
            return
        try:
            telemetry.record_usage(
                self.index, role=role, session_id=self.session_id,
                model=self.model or None, **kwargs,
            )
        except (AtlasError, OSError, sqlite3.Error, ValueError):
            pass

    def _log_error(self, command: str, error_kind: str, message: str):
        if not self._log_telemetry:
            return
        try:
            telemetry.record_error(
                self.index, command=command, error_kind=error_kind, message=message,
                role=self._role_reloader.role_name or 'admin', session_id=self.session_id,
            )
        except (AtlasError, OSError, sqlite3.Error, ValueError):
            pass

    def consult(self, query: str, *, scope: str = 'root', limit: int = 3,
                max_chars: int = 9000, related_limit: int = 8,
                graph: bool = True, guide: bool = True, as_json: bool = True):
        t0 = time.perf_counter()
        role = self.role
        scope_loc = view.localize(self.index, [scope])[0]
        metrics = {}
        res = consult_mod.consult(
            self.index, query, scope_loc, limit, max_chars, related_limit,
            graph, guide, as_json, role=role, metrics_out=metrics,
        )
        self._log(
            role=role,
            command='consult', query=query,
            filters=telemetry.redact_filters(self.index, scope=scope_loc),
            hit_count=metrics.get('hit_count', 0),
            conjunctive_hits=metrics.get('conjunctive_hits', 0),
            outside_filter_hits=metrics.get('outside_filter_hits', 0),
            outside_locations=metrics.get('outside_locations', []),
            bridges=metrics.get('bridges', []),
            ms=(time.perf_counter() - t0) * 1000.0,
            refs_read=metrics.get('refs_read', []),
        )
        return res

    def search(self, query: str, *, scope: str = 'root', limit: int = 6,
               max_chars: int | None = None, as_json: bool = True):
        t0 = time.perf_counter()
        role = self.role
        scope_loc = view.localize(self.index, [scope])[0]
        metrics = {}
        res = view.find(
            self.index, query, scope_loc, limit, max_chars, as_json,
            role=role, metrics_out=metrics,
        )
        of = metrics.get('outside_filter')
        self._log(
            role=role,
            command='search', query=query,
            filters=telemetry.redact_filters(self.index, scope=scope_loc),
            hit_count=metrics.get('hit_count', 0),
            conjunctive_hits=metrics.get('conjunctive_hits', 0),
            outside_filter_hits=of['elsewhere_allowed'] if of else 0,
            outside_locations=of.get('top_locations', []) if of else [],
            bridges=metrics.get('bridges', []),
            ms=(time.perf_counter() - t0) * 1000.0,
            refs_read=metrics.get('refs_read', []),
        )
        return res

    def read(self, references: list[str], *, section: bool = False, neighbors: int = 0,
             max_chars: int = 12000, offset: int = 0, verify: bool = False, as_json: bool = True):
        t0 = time.perf_counter()
        role = self.role
        locs = view.localize(self.index, list(references))
        metrics = {}
        res = view.read(
            self.index, locs, max_chars, offset, verify, as_json, neighbors, section,
            role=role, metrics_out=metrics,
        )
        hit_count = metrics.get('hit_count', 0)
        self._log(
            role=role,
            command='read', query='', filters={},
            hit_count=hit_count, conjunctive_hits=hit_count,
            ms=(time.perf_counter() - t0) * 1000.0,
            refs_read=metrics.get('refs_read', []),
        )
        return res

    def overview(self, *args, scope: str = 'root', limit: int = 50, offset: int = 0,
                 max_chars: int = 6000, as_json: bool = True, full: bool = False,
                 guide: bool = True, **kwargs):
        role = self.role
        scope_loc = view.localize(self.index, [scope])[0]
        for key in ('to', 'source'):  # absolute paths of original files, as the CLI accepts them
            if kwargs.get(key):
                kwargs[key] = view.localize(self.index, [kwargs[key]])[0]
        if not args:
            return overview.summary(self.index, scope_loc, max_chars, as_json, role=role, full=full, guide=guide)
        data = overview.inventory(self.index, *args, scope=scope_loc, limit=limit, offset=offset, role=role, full=full, guide=guide, **kwargs)
        return data if as_json else overview.render(data, max_chars)

    def explore(self, reference: str = 'root', *, offset: int = 0, max_chars: int | None = None) -> dict:
        role = self.role
        selector = view.localize(self.index, [reference])[0]
        data = view.explore(self.index, selector, max_chars, offset, as_json=True, role=role)
        path = guides.scope_of(self.index, selector, role=role)
        return data | {'guidance': guides.chain(self.index, [path], role=role)}

    def table_list(self, *, scope: str = '', offset: int = 0,
                   max_chars: int | None = 8000, full: bool = False) -> dict:
        role = self.role
        scope_loc = view.localize(self.index, [scope])[0] if scope and scope not in ('.', 'root') else scope
        budget = max_chars if max_chars is not None else (200000 if full else 8000)
        return tables.list_tables(
            self.index, allowed_paths=role, scope=scope_loc,
            offset=offset, max_chars=budget, full=full,
        )

    def table_schema(self, name: str) -> dict:
        return tables.table_schema(self.index, name, allowed_paths=self.role)

    def table_query(self, name: str, query: str | None = None, *, where=(), exact: bool = False,
                    min_vals=(), max_vals=(), joins=(), group_by: str | None = None,
                    sort: str | None = None, limit: int = 20, offset: int = 0,
                    max_chars: int = 8000, guide: bool = True) -> dict:
        role = self.role
        data = tables.query_table(
            self.index, name, text=query, where=where, exact=exact,
            min_vals=min_vals, max_vals=max_vals, joins=joins,
            group_by=group_by, sort=sort, limit=limit, offset=offset,
            max_chars=max_chars, allowed_paths=role, guide=guide,
        )
        of = data.get('outside_filter')
        self._log(
            role=role,
            command='table_query', query=query or '',
            filters=telemetry.redact_filters(self.index, table=name, where=where, min_vals=min_vals, max_vals=max_vals, joins=joins),
            hit_count=data['returned'], conjunctive_hits=data.get('conjunctive_hits', data['returned']),
            outside_filter_hits=of['elsewhere_allowed'] if of else 0,
            outside_locations=of.get('top_locations', []) if of else [],
            bridges=data.get('bridges', []),
            ms=data.get('ms', 0.0),
        )
        return data

    def table_count(self, name: str, query: str | None = None, *, where=(), exact: bool = False,
                    min_vals=(), max_vals=(), joins=(), by: str | None = None,
                    stats: str | None = None, limit: int = 50, guide: bool = True) -> dict:
        role = self.role
        data = tables.count_table(
            self.index, name, text=query, where=where, exact=exact,
            min_vals=min_vals, max_vals=max_vals, joins=joins,
            by=by, stats=stats, limit=limit, allowed_paths=role, guide=guide,
        )
        of = data.get('outside_filter')
        self._log(
            role=role,
            command='table_count', query=query or '',
            filters=telemetry.redact_filters(self.index, table=name, where=where, min_vals=min_vals, max_vals=max_vals, joins=joins),
            hit_count=data['count'], conjunctive_hits=data['count'],
            outside_filter_hits=of['elsewhere_allowed'] if of else 0,
            outside_locations=of.get('top_locations', []) if of else [],
            ms=data.get('ms', 0.0),
        )
        return data

    def flag(self, topic: str, *, reason: str = 'other', note: str = '',
             query: str = '', cited_refs=()) -> dict:
        return telemetry.add_flag(
            self.index, reason=reason, topic=topic, note=note, query=query,
            cited_refs=cited_refs, role=self.role, session_id=self.session_id,
            source='flag_for_review',
        )

    def status(self) -> dict:
        return view.report(self.index, role=self.role)

    def tools_schema(self) -> list[dict]:
        """Return allowed tool definitions (compatible with MCP and LLM function-calling)."""
        supported = {
            'consult', 'search', 'read', 'overview', 'guide', 'explore',
            'table_list', 'table_schema', 'table_query', 'table_count',
            'status', 'flag_for_review',
        }
        role = self.role
        readonly = self._role_reloader.locked_readonly or bool(role is not None and role.is_readonly)
        ts_allow = TOOLSETS[self.toolset]
        out = []
        for t in TOOLS:
            name = t['name']
            if name not in supported:
                continue
            if ts_allow is not None and name not in ts_allow:
                continue
            if readonly:
                if name in ADMIN_ONLY_TOOLS:
                    continue
                if not t['annotations']['readOnlyHint'] and name not in READONLY_EXTRA_TOOLS:
                    continue
            out.append(t)
        return out

    def call_tool(self, name: str, arguments: dict | None = None) -> dict:
        """Dispatch one LLM tool call in-process under the immutable role boundary."""
        args = arguments or {}
        try:
            allowed = {t['name'] for t in self.tools_schema()}
            if name not in allowed:
                raise AtlasError('Unknown or disallowed tool: ' + str(name))
            if name == 'consult':
                return self.consult(
                    args['query'], scope=args.get('scope', 'root'),
                    limit=args.get('limit', 3), max_chars=args.get('max_chars', 9000),
                )
            if name == 'search':
                return self.search(
                    args['query'], scope=args.get('scope', 'root'),
                    limit=args.get('limit', 6), max_chars=args.get('max_chars'),
                )
            if name == 'explore':
                return self.explore(args.get('reference', 'root'), offset=args.get('offset', 0),
                                    max_chars=args.get('max_chars'))
            if name == 'read':
                return {'records': self.read(
                    args['references'], section=bool(args.get('section', False)),
                    neighbors=args.get('neighbors', 0), max_chars=args.get('max_chars', 12000),
                    offset=args.get('offset', 0), verify=bool(args.get('verify', False)),
                )}
            if name == 'overview':
                parts = [args[k] for k in ('facet', 'key', 'value') if args.get(k) is not None]
                return self.overview(
                    *parts, scope=args.get('scope', 'root'),
                    limit=args.get('limit', 50), offset=args.get('offset', 0),
                    max_chars=args.get('max_chars', 6000), full=args.get('full', False),
                    orphans=args.get('orphans', False), broken=args.get('broken', False),
                    metadata=args.get('metadata', False), every=args.get('all', False),
                    to=args.get('to'), source=args.get('from'), by=args.get('by'), timeline=args.get('timeline', False),
                )
            if name == 'guide':
                return guides.show(self.index, args.get('scope', 'root'), role=self.role)
            if name == 'table_list':
                full = bool(args.get('full', False))
                return self.table_list(
                    scope=args.get('scope', ''),
                    offset=args.get('offset', 0),
                    max_chars=args.get('max_chars', 200000 if full else 8000),
                    full=full,
                )
            if name == 'table_schema':
                return self.table_schema(args['table'])
            if name == 'table_query':
                return self.table_query(
                    args['table'], query=args.get('query'),
                    where=args.get('where') or (), exact=bool(args.get('exact', False)),
                    min_vals=args.get('min') or (), max_vals=args.get('max') or (),
                    joins=args.get('joins') or (), group_by=args.get('group_by'),
                    sort=args.get('sort'), limit=args.get('limit', 20),
                    offset=args.get('offset', 0), max_chars=args.get('max_chars', 8000),
                )
            if name == 'table_count':
                return self.table_count(
                    args['table'], query=args.get('query'),
                    where=args.get('where') or (), exact=bool(args.get('exact', False)),
                    min_vals=args.get('min') or (), max_vals=args.get('max') or (),
                    joins=args.get('joins') or (), by=args.get('by'),
                    stats=args.get('stats'), limit=args.get('limit', 50),
                )
            if name == 'flag_for_review':
                return self.flag(
                    args['topic'], reason=args.get('reason', 'other'),
                    note=args.get('note', ''), query=args.get('query', ''),
                    cited_refs=args.get('cited_refs') or (),
                )
            if name == 'status':
                return self.status()
            raise AtlasError('Unknown tool: ' + str(name))
        except (AtlasError, OSError, sqlite3.Error, ValueError, KeyError, TypeError) as exc:
            self._log_error(str(name), type(exc).__name__, str(exc))
            raise
