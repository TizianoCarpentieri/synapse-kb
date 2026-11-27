"""In-process Python client for custom LLM, voice (STT -> LLM -> TTS), and backend harnesses.

Binds immutably to a workspace (and optional consultation role + session ID),
running directly against SQLite snapshots in-process with zero subprocess cold
start and zero network calls. Exposes tool JSON schemas matching the MCP server
so any custom LLM harness (OpenAI, Anthropic, Gemini, local vLLM/Ollama) can
dispatch tool calls directly with `client.call_tool(name, arguments)`.
"""
from __future__ import annotations

from pathlib import Path
import time
import uuid

from . import consult as consult_mod
from . import guides, memory, overview, roles, tables, telemetry, view
from .common import AtlasError
from .mcp_server import ADMIN_ONLY_TOOLS, READONLY_EXTRA_TOOLS, TOOLS
from .workspace import load_workspace


class SynapseClient:
    """Fast in-process consultation boundary for custom agent and voice harnesses."""

    def __init__(self, workspace: str | Path, *, role: str | None = None,
                 session_id: str | None = None, index: str | Path | None = None):
        if index is not None:
            self.workspace = Path(workspace).resolve() if workspace else None
            self.index = Path(index).resolve()
        else:
            ws_path, _, _ = load_workspace(workspace)
            self.workspace = ws_path
            self.index = ws_path / '_atlas'
        if not (self.index / 'atlas.sqlite').is_file():
            raise AtlasError('Index missing. Run init or update first.')
        self.role = roles.load_role(self.index, role)
        self.session_id = session_id or ('py-' + uuid.uuid4().hex[:12])

    @property
    def role_name(self) -> str | None:
        return self.role.name if self.role is not None else None

    @property
    def is_readonly(self) -> bool:
        return bool(self.role is not None and self.role.is_readonly)

    def system_guidance(self) -> str:
        """Return root + role guidance text suitable for a harness system prompt."""
        return guides.system_guidance(self.index, self.role)

    def _log(self, **kwargs):
        try:
            telemetry.record_usage(self.index, role=self.role, session_id=self.session_id, **kwargs)
        except (AtlasError, OSError, ValueError):
            pass

    def consult(self, query: str, *, scope: str = 'root', limit: int = 3,
                max_chars: int = 9000, related_limit: int = 8,
                graph: bool = True, guide: bool = True, as_json: bool = True):
        t0 = time.perf_counter()
        scope_loc = view.localize(self.index, [scope])[0]
        metrics = {}
        res = consult_mod.consult(
            self.index, query, scope_loc, limit, max_chars, related_limit,
            graph, guide, as_json, role=self.role, metrics_out=metrics,
        )
        self._log(
            command='consult', query=query,
            filters=telemetry.redact_filters(self.index, scope=scope_loc),
            hit_count=metrics.get('hit_count', 0),
            conjunctive_hits=metrics.get('conjunctive_hits', 0),
            outside_filter_hits=metrics.get('outside_filter_hits', 0),
            outside_locations=metrics.get('outside_locations', []),
            ms=(time.perf_counter() - t0) * 1000.0,
            refs_read=metrics.get('refs_read', []),
        )
        return res

    def search(self, query: str, *, scope: str = 'root', limit: int = 6,
               max_chars: int | None = None, as_json: bool = True):
        t0 = time.perf_counter()
        scope_loc = view.localize(self.index, [scope])[0]
        data = view.find(self.index, query, scope_loc, limit, max_chars, True, role=self.role)
        of = data.get('outside_filter')
        self._log(
            command='search', query=query,
            filters=telemetry.redact_filters(self.index, scope=scope_loc),
            hit_count=len(data['risultati']),
            conjunctive_hits=data.get('conjunctive_hits', 0),
            outside_filter_hits=of['elsewhere_allowed'] if of else 0,
            outside_locations=of.get('top_locations', []) if of else [],
            ms=(time.perf_counter() - t0) * 1000.0,
            refs_read=[r['ref'] for r in data['risultati']],
        )
        if as_json:
            return data
        return view.find(self.index, query, scope_loc, limit, max_chars, False, role=self.role)

    def read(self, references: list[str], *, section: bool = False, neighbors: int = 0,
             max_chars: int = 12000, offset: int = 0, verify: bool = False, as_json: bool = True):
        t0 = time.perf_counter()
        locs = view.localize(self.index, list(references))
        data = view.read(self.index, locs, max_chars, offset, verify, True, neighbors, section, role=self.role)
        self._log(
            command='read', query='', filters={},
            hit_count=len(data), conjunctive_hits=len(data),
            ms=(time.perf_counter() - t0) * 1000.0,
            refs_read=[r.get('ref', '') for r in data if r.get('ref')],
        )
        if as_json:
            return data
        return view.read(self.index, locs, max_chars, offset, verify, False, neighbors, section, role=self.role)

    def overview(self, *args, scope: str = 'root', limit: int = 50, offset: int = 0,
                 max_chars: int = 6000, as_json: bool = True, full: bool = False, **kwargs):
        scope_loc = view.localize(self.index, [scope])[0]
        for key in ('to', 'source'):  # absolute paths of original files, as the CLI accepts them
            if kwargs.get(key):
                kwargs[key] = view.localize(self.index, [kwargs[key]])[0]
        if not args:
            return overview.summary(self.index, scope_loc, max_chars, as_json, role=self.role, full=full)
        data = overview.inventory(self.index, *args, scope=scope_loc, limit=limit, offset=offset, role=self.role, full=full, **kwargs)
        return data if as_json else overview.render(data, max_chars)

    def explore(self, reference: str = 'root', *, offset: int = 0, max_chars: int | None = None) -> dict:
        selector = view.localize(self.index, [reference])[0]
        data = view.explore(self.index, selector, max_chars, offset, as_json=True, role=self.role)
        path = guides.scope_of(self.index, selector, role=self.role)
        return data | {'guidance': guides.chain(self.index, [path], role=self.role)}

    def table_list(self) -> dict:
        return tables.list_tables(self.index, allowed_paths=self.role)

    def table_schema(self, name: str) -> dict:
        return tables.table_schema(self.index, name, allowed_paths=self.role)

    def table_query(self, name: str, query: str | None = None, *, where=(), exact: bool = False,
                    min_vals=(), max_vals=(), joins=(), group_by: str | None = None,
                    sort: str | None = None, limit: int = 20, offset: int = 0,
                    max_chars: int = 8000) -> dict:
        data = tables.query_table(
            self.index, name, text=query, where=where, exact=exact,
            min_vals=min_vals, max_vals=max_vals, joins=joins,
            group_by=group_by, sort=sort, limit=limit, offset=offset,
            max_chars=max_chars, allowed_paths=self.role,
        )
        of = data.get('outside_filter')
        self._log(
            command='table_query', query=query or '',
            filters=telemetry.redact_filters(self.index, table=name, where=where, min_vals=min_vals, max_vals=max_vals, joins=joins),
            hit_count=data['returned'], conjunctive_hits=data.get('conjunctive_hits', data['returned']),
            outside_filter_hits=of['elsewhere_allowed'] if of else 0,
            outside_locations=of.get('top_locations', []) if of else [],
            ms=data.get('ms', 0.0),
        )
        return data

    def table_count(self, name: str, query: str | None = None, *, where=(), exact: bool = False,
                    min_vals=(), max_vals=(), joins=(), by: str | None = None,
                    stats: str | None = None, limit: int = 50) -> dict:
        data = tables.count_table(
            self.index, name, text=query, where=where, exact=exact,
            min_vals=min_vals, max_vals=max_vals, joins=joins,
            by=by, stats=stats, limit=limit, allowed_paths=self.role,
        )
        of = data.get('outside_filter')
        self._log(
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
        out = []
        for t in TOOLS:
            name = t['name']
            if name not in supported:
                continue
            if self.is_readonly:
                if name in ADMIN_ONLY_TOOLS:
                    continue
                if not t['annotations']['readOnlyHint'] and name not in READONLY_EXTRA_TOOLS:
                    continue
            out.append(t)
        return out

    def call_tool(self, name: str, arguments: dict | None = None) -> dict:
        """Dispatch one LLM tool call in-process under the immutable role boundary."""
        args = arguments or {}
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
            return self.table_list()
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
