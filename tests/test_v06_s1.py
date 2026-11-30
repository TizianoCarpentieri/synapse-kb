"""Deterministic unit, migration, and security tests for v0.6.0 Step 1 (S1.1–S1.5)."""
from __future__ import annotations

import io
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest import mock

from atlas_core import (
    cli,
    client as client_mod,
    common,
    index as index_mod,
    memory,
    overview,
    roles,
    tables,
    telemetry,
    view,
    workspace,
)
from atlas_core.common import AtlasError
from atlas_core.index import connect, meta, reference
from atlas_core.mcp_server import Server
from tests.fixtures import make_pdf, put


def _make_multi_sheet_xlsx(path: Path, n_rows: int = 210):
    import zipfile
    path.parent.mkdir(parents=True, exist_ok=True)
    ns = 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'
    rns = 'http://schemas.openxmlformats.org/officeDocument/2006/relationships'
    sheet_rows = ['<row r="1"><c r="A1" t="inlineStr"><is><t>sku</t></is></c>'
                  '<c r="B1" t="inlineStr"><is><t>qty</t></is></c></row>']
    for r in range(2, n_rows + 2):
        sheet_rows.append(
            f'<row r="{r}"><c r="A{r}" t="inlineStr"><is><t>ITEM{r - 1:04d}</t></is></c>'
            f'<c r="B{r}"><v>{r}</v></c></row>'
        )
    sheet_xml = f'<worksheet xmlns="{ns}"><sheetData>{"".join(sheet_rows)}</sheetData></worksheet>'
    with zipfile.ZipFile(path, 'w') as z:
        z.writestr(
            'xl/workbook.xml',
            f'<?xml version="1.0" encoding="UTF-8"?><workbook xmlns="{ns}" xmlns:r="{rns}"><sheets>'
            f'<sheet name="Q1" sheetId="1" r:id="rId1"/><sheet name="Q2" sheetId="2" r:id="rId2"/>'
            f'</sheets></workbook>',
        )
        z.writestr(
            'xl/_rels/workbook.xml.rels',
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
            '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet2.xml"/>'
            '</Relationships>',
        )
        z.writestr('xl/worksheets/sheet1.xml', sheet_xml)
        z.writestr('xl/worksheets/sheet2.xml', sheet_xml)


def _run_cli(argv):
    args = cli.parser().parse_args(argv)
    return cli.run(args)


def _rpc(srv: Server, method: str, params=None, ident=1):
    buf = srv.stdout
    pos = buf.tell()
    srv.handle({'jsonrpc': '2.0', 'id': ident, 'method': method, 'params': params or {}})
    buf.seek(pos)
    return json.loads(buf.readline().decode('utf-8'))


def _bump_file(path: Path, text: str):
    """Write file and advance mtime_ns so (mtime_ns, size) changes deterministically."""
    old_mtime = path.stat().st_mtime_ns if path.exists() else 0
    path.write_text(text, encoding='utf-8')
    st = path.stat()
    if st.st_mtime_ns <= old_mtime:
        os.utime(path, ns=(st.st_atime_ns, old_mtime + 10_000_000))


class S1SnapshotDemotionTests(unittest.TestCase):
    """S1.1: Live-first two-phase FTS5 demotion (R1), tables.probe priority, and v0.5 migration."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='synapse_s1_snap_')
        self.root = Path(self.tmp.name)
        self.src = self.root / 'docs'
        self.ws = self.root / 'ws'
        self.idx = self.ws / '_atlas'

        # Live prose documents with single mention of target terms
        for i in range(1, 5):
            put(
                self.src / 'live' / f'policy_{i}.md',
                f'# Live Policy {i}\n\nStandard lithium return protocol applies for batch {i}.\n',
            )
        put(
            self.src / 'live' / 'other.md',
            '# Other Notes\n\nGeneral lithium storage reminder only.\n',
        )

        # Snapshot copies with heavy term repetition (strictly stronger BM25!) that would
        # saturate LIMIT 64 if snapshots were not demoted in a two-phase query.
        for i in range(1, 70):
            put(
                self.src / 'Backup' / f'copy_{i:02d}.md',
                f'# Archived Policy {i}\n\n'
                + 'lithium return protocol ' * 12
                + f'legacy revision {i}.\n',
            )
        # Snapshot-only exact match (not present conjunctively in live sources)
        put(
            self.src / 'History' / 'legacy_only.md',
            '# Legacy Seal\n\nChromium seal inspection procedure for discontinued units.\n',
        )

        # Tabular data: live CSV is LARGER (320 rows) than Backup CSV (210 rows) so old
        # `ORDER BY row_count ASC` would have ranked Backup/ ahead of live catalog/.
        live_rows = ['sku,title,category,price'] + [
            f'SKU{i:04d},Titanium Valve {i},Valves,{50 + i}.00' for i in range(1, 321)
        ]
        snap_rows = ['sku,title,category,price'] + [
            f'SKU{i:04d},Titanium Valve {i},Valves,{40 + i}.00' for i in range(1, 211)
        ]
        put(self.src / 'catalog' / 'valves.csv', '\n'.join(live_rows) + '\n')
        put(self.src / 'Backup' / 'valves_old.csv', '\n'.join(snap_rows) + '\n')

        workspace.init_workspace(self.ws, source=self.src)
        cli.update(self.src, self.idx)

    def tearDown(self):
        self.tmp.cleanup()

    def test_live_prose_ranks_ahead_of_high_bm25_snapshots_and_scope_inside_snapshot_works(self):
        with connect(self.idx) as db:
            self.assertEqual(meta(db, 'has_snapshots'), '1')
            snap_map = {r['path']: r['is_snapshot'] for r in db.execute('SELECT path, is_snapshot FROM sources')}
            self.assertEqual(snap_map['live/policy_1.md'], 0)
            self.assertEqual(snap_map['Backup/copy_01.md'], 1)
            self.assertEqual(snap_map['History/legacy_only.md'], 1)
            self.assertEqual(snap_map['catalog/valves.csv'], 0)
            self.assertEqual(snap_map['Backup/valves_old.csv'], 1)

        # 1. With limit=4 (exact number of live conjunctive docs), ZERO Backup/ docs appear
        #    even though 69 Backup/ docs have much stronger BM25!
        res4 = view.find(self.idx, 'lithium return protocol', limit=4, as_json=True)
        paths4 = [r['fonte'] for r in res4['risultati']]
        self.assertEqual(len(paths4), 4)
        self.assertTrue(all(p.startswith('live/') for p in paths4), paths4)

        # 2. With limit=6 (> 4 live docs), ALL 4 live docs rank strictly ahead of Backup/ backfill
        res6 = view.find(self.idx, 'lithium return protocol', limit=6, as_json=True)
        paths6 = [r['fonte'] for r in res6['risultati']]
        self.assertEqual(len(paths6), 6)
        self.assertTrue(all(p.startswith('live/') for p in paths6[:4]), paths6)
        self.assertTrue(all(p.startswith('Backup/') for p in paths6[4:]), paths6)

        # 3. When live has 0 conjunctive matches (even if live has partial OR/word matches),
        #    snapshot conjunctive match IS still returned.
        snap_only = view.find(self.idx, 'chromium seal inspection', limit=4, as_json=True)
        self.assertEqual(snap_only['risultati'][0]['fonte'], 'History/legacy_only.md')

        # 4. Scoping directly into a snapshot folder or snapshot file does NOT filter out snapshots.
        scoped_dir = view.find(self.idx, 'lithium return protocol', scope='Backup', limit=3, as_json=True)
        self.assertEqual(len(scoped_dir['risultati']), 3)
        self.assertTrue(all(r['fonte'].startswith('Backup/') for r in scoped_dir['risultati']))
        scoped_file = view.find(self.idx, 'lithium return protocol', scope='Backup/copy_01.md', limit=3, as_json=True)
        self.assertEqual([r['fonte'] for r in scoped_file['risultati']], ['Backup/copy_01.md'])

        # 5. Exhaustive pagination (`all_matches=True`) still enumerates every match with exact total.
        all_p1 = view.find(self.idx, 'lithium return protocol', limit=10, all_matches=True, as_json=True)
        self.assertEqual(all_p1['totale_passaggi'], 73)
        self.assertEqual(all_p1['continua_offset'], 10)

        # 6. `tables.probe` ranks live `valves` strictly ahead of smaller snapshot `valves_old`.
        phits = tables.probe(self.idx, 'Titanium Valve')
        self.assertGreaterEqual(len(phits), 2)
        self.assertEqual(phits[0]['source_path'], 'catalog/valves.csv')
        self.assertEqual(phits[1]['source_path'], 'Backup/valves_old.csv')
        # Scoping probe inside Backup returns the snapshot table directly
        phits_snap = tables.probe(self.idx, 'Titanium Valve', scope_prefix='Backup')
        self.assertEqual([h['source_path'] for h in phits_snap], ['Backup/valves_old.csv'])

        # 7. Turning off snapshot_folders clears flags in-place without re-extracting sources.
        upd_off = cli.update(self.src, self.idx, snapshot_folders=[])
        self.assertEqual(upd_off['aggiornati'], 0)
        with connect(self.idx) as db:
            self.assertEqual(meta(db, 'has_snapshots'), '0')
            self.assertEqual(db.execute('SELECT count(*) FROM sources WHERE is_snapshot=1').fetchone()[0], 0)
        with tables.connect_tables(self.idx) as tdb:
            self.assertEqual(tdb.execute('SELECT count(*) FROM tables_catalog WHERE is_snapshot=1').fetchone()[0], 0)

    def test_v05_index_readonly_compat_and_in_place_migration_without_reextraction(self):
        # Downgrade the index to exact v0.5 schema: no `is_snapshot` on `sources` or
        # `tables_catalog`, no `meta('has_snapshots')`, and no `census_scope_facet` index.
        with connect(self.idx, write=True) as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('DROP INDEX IF EXISTS census_scope_facet')
            db.execute("DELETE FROM meta WHERE key='has_snapshots'")
            db.execute(
                'CREATE TABLE sources_v05('
                'id INTEGER PRIMARY KEY AUTOINCREMENT,path TEXT UNIQUE NOT NULL,sha TEXT,size INTEGER,mtime INTEGER,'
                'cache TEXT,status TEXT NOT NULL,warnings TEXT NOT NULL,kind TEXT,root_node INTEGER,words INTEGER DEFAULT 0)'
            )
            db.execute(
                'INSERT INTO sources_v05 SELECT id,path,sha,size,mtime,cache,status,warnings,kind,root_node,words FROM sources'
            )
            db.execute('DROP TABLE sources')
            db.execute('ALTER TABLE sources_v05 RENAME TO sources')
            db.commit()
        with tables.connect_tables(self.idx, write=True) as tdb:
            tdb.execute('BEGIN IMMEDIATE')
            tdb.execute(
                'CREATE TABLE tc_v05 ('
                'name TEXT PRIMARY KEY, data_table TEXT NOT NULL, fts_table TEXT, source_path TEXT NOT NULL,'
                'source_sha TEXT NOT NULL, sheet TEXT NOT NULL DEFAULT "", row_count INTEGER NOT NULL,'
                'col_count INTEGER NOT NULL, header_row INTEGER NOT NULL DEFAULT 1, delimiter TEXT NOT NULL DEFAULT "",'
                'encoding TEXT NOT NULL DEFAULT "utf-8", primary_key_cols TEXT NOT NULL DEFAULT "[]",'
                'warnings TEXT NOT NULL DEFAULT "[]", built_at TEXT NOT NULL)'
            )
            tdb.execute(
                'INSERT INTO tc_v05 SELECT name,data_table,fts_table,source_path,source_sha,sheet,row_count,col_count,'
                'header_row,delimiter,encoding,primary_key_cols,warnings,built_at FROM tables_catalog'
            )
            tdb.execute('DROP TABLE tables_catalog')
            tdb.execute('ALTER TABLE tc_v05 RENAME TO tables_catalog')
            tdb.commit()

        # Read-only operations MUST work cleanly on an unmigrated v0.5 index before update.
        self.assertTrue(view.find(self.idx, 'lithium return protocol', as_json=True)['risultati'])
        self.assertTrue(tables.probe(self.idx, 'Titanium Valve'))
        self.assertEqual(tables.list_tables(self.idx)['count'], 2)
        self.assertTrue(overview.inventory(self.idx, 'sources')['groups'])

        # In-place migration via `update`: zero re-extraction of existing sources!
        migrated = cli.update(self.src, self.idx)
        self.assertEqual(migrated['aggiornati'], 0)
        self.assertEqual(migrated['nuovi'], 0)
        self.assertEqual(migrated['invariati'], migrated['fonti'])

        with connect(self.idx) as db:
            cols = {r[1] for r in db.execute('PRAGMA table_info(sources)')}
            self.assertIn('is_snapshot', cols)
            self.assertEqual(meta(db, 'has_snapshots'), '1')
            self.assertEqual(
                db.execute("SELECT 1 FROM sqlite_master WHERE type='index' AND name='census_scope_facet'").fetchone()[0],
                1,
            )
            self.assertEqual(db.execute("SELECT is_snapshot FROM sources WHERE path='Backup/copy_01.md'").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT is_snapshot FROM sources WHERE path='live/policy_1.md'").fetchone()[0], 0)
        with tables.connect_tables(self.idx) as tdb:
            tcols = {r[1] for r in tdb.execute('PRAGMA table_info(tables_catalog)')}
            self.assertIn('is_snapshot', tcols)
            self.assertEqual(
                tdb.execute("SELECT is_snapshot FROM tables_catalog WHERE source_path='Backup/valves_old.csv'").fetchone()[0],
                1,
            )


class S1TableListTests(unittest.TestCase):
    """S1.2: Compact grouped `table list`, 12-join cap unless --full, pagination, scope, CLI/MCP/Client parity."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='synapse_s1_tlist_')
        self.root = Path(self.tmp.name)
        self.src = self.root / 'docs'
        self.ws = self.root / 'ws'
        self.idx = self.ws / '_atlas'

        # 6 CSV tables in sales/ sharing `sku` -> C(6,2) = 15 candidate joins (> 12 cap!)
        for idx in range(1, 7):
            rows = ['sku,metric,note'] + [f'ITEM{r:04d},{r * idx},Sales table {idx} row {r}' for r in range(1, 210)]
            put(self.src / 'sales' / f'sheet_{idx}.csv', '\n'.join(rows) + '\n')

        # 2 CSV tables in ops/ sharing `sku` (for scope filtering & role isolation tests)
        for idx in range(1, 3):
            rows = ['sku,warehouse,qty'] + [f'ITEM{r:04d},WH{idx},{r}' for r in range(1, 210)]
            put(self.src / 'ops' / f'stock_{idx}.csv', '\n'.join(rows) + '\n')

        # Multi-sheet XLSX so two tables share the same `source_path`
        _make_multi_sheet_xlsx(self.src / 'sales' / 'multi.xlsx', n_rows=210)

        workspace.init_workspace(self.ws, source=self.src)
        cli.update(self.src, self.idx)
        roles.init_role(self.idx, 'external_sales', preset='external', exclude=['ops/**'], author='Owner')

    def tearDown(self):
        self.tmp.cleanup()

    def test_grouped_text_join_cap_pagination_scope_and_mcp_client_parity(self):
        # 1. Default CLI text groups multi-sheet source_path and caps joins at 12
        txt_default = _run_cli(['table', 'list', '--workspace', str(self.ws)])
        self.assertIn('sales/multi.xlsx (2 tables', txt_default)
        self.assertIn('more candidate join(s): pass --full', txt_default)
        self.assertLessEqual(len(txt_default), 8000)

        # 2. Italian alias `--completo` and English `--full` expose all joins (>= 15)
        txt_full = _run_cli(['tabella', 'elenco', '--completo', '--workspace', str(self.ws)])
        self.assertNotIn('pass --full', txt_full)
        json_default = _run_cli(['table', 'list', '--json', '--workspace', str(self.ws)])
        json_full = _run_cli(['table', 'list', '--full', '--json', '--workspace', str(self.ws)])
        self.assertEqual(json_default['count'], 10)
        self.assertGreaterEqual(json_default['total_joins'], 15)
        self.assertLessEqual(len(json_default['joins']), 12)
        self.assertEqual(len(json_full['joins']), json_full['total_joins'])
        self.assertEqual(json_full['joins_omitted'], 0)

        # 3. Pagination via `--max-chars` and `--offset` covers every table cleanly without duplicates
        seen_names = []
        offset = 0
        while True:
            page = _run_cli(['table', 'list', '--json', '--max-chars', '900', '--offset', str(offset), '--workspace', str(self.ws)])
            self.assertTrue(page['tables'])
            seen_names.extend(t['name'] for t in page['tables'])
            if page['continua_offset'] is None:
                break
            self.assertGreater(page['continua_offset'], offset)
            offset = page['continua_offset']
        self.assertEqual(len(seen_names), 10)
        self.assertEqual(len(set(seen_names)), 10)

        # Text pagination respects tight `--max-chars` and prints continuation command
        txt_small = _run_cli(['table', 'list', '--max-chars', '650', '--workspace', str(self.ws)])
        self.assertLessEqual(len(txt_small), 650)
        self.assertIn('repeat with --offset', txt_small)

        # 4. Scope filtering (`--scope` / `--ambito`) + role isolation on excluded scope
        scoped = _run_cli(['tabella', 'elenco', '--ambito', 'ops', '--json', '--workspace', str(self.ws)])
        self.assertEqual(scoped['count'], 2)
        self.assertTrue(all(t['source_path'].startswith('ops/') for t in scoped['tables']))
        with self.assertRaises(AtlasError) as ctx:
            _run_cli(['table', 'list', '--scope', 'ops', '--role', 'external_sales', '--workspace', str(self.ws)])
        self.assertIn('Not found', str(ctx.exception))

        # 5. MCP `table_list` and `SynapseClient.table_list` parity
        srv = Server(self.idx, self.ws, stdin=io.BytesIO(), stdout=io.BytesIO())
        t_schema = next(t for t in _rpc(srv, 'tools/list')['result']['tools'] if t['name'] == 'table_list')
        self.assertTrue({'scope', 'offset', 'max_chars', 'full'} <= set(t_schema['inputSchema']['properties']))
        mcp_res = _rpc(srv, 'tools/call', {
            'name': 'table_list',
            'arguments': {'scope': 'sales', 'max_chars': 1500, 'offset': 0, 'full': False},
        })['result']
        self.assertFalse(mcp_res['isError'])
        mcp_data = mcp_res['structuredContent']

        kb = client_mod.SynapseClient(self.ws)
        cli_data = kb.call_tool('table_list', {'scope': 'sales', 'max_chars': 1500, 'offset': 0, 'full': False})
        self.assertEqual(mcp_data, cli_data)
        self.assertEqual(cli_data['count'], 8)
        self.assertEqual(cli_data['scope'], 'sales')
        self.assertLessEqual(len(cli_data['joins']), 12)


class S1ReadOffsetAndOverviewTests(unittest.TestCase):
    """S1.3 (`read --offset` guardrail) & S1.4 (concise `overview <facet>` + `census_scope_facet`)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='synapse_s1_read_ov_')
        self.root = Path(self.tmp.name)
        self.src = self.root / 'docs'
        self.ws = self.root / 'ws'
        self.idx = self.ws / '_atlas'

        lines = [f'Line {i:02d}: alpha beta gamma delta epsilon value_{i:02d}' for i in range(1, 80)]
        put(self.src / 'guides' / 'manual.md', '# Operations Manual\n\n' + '\n'.join(lines) + '\n')
        put(self.src / 'guides' / 'people.md', '---\nowner: Alice\n---\n\n# Team\n\nToday we met Marco Rossi in Milan.\n')
        for i in range(10):
            put(self.src / 'unread' / f'legacy_{i:02d}.doc', f'unsupported binary {i}')
        (self.src / 'scans').mkdir(parents=True, exist_ok=True)
        make_pdf(self.src / 'scans' / 'scan_01.pdf', '')
        make_pdf(self.src / 'scans' / 'scan_02.pdf', '')

        workspace.init_workspace(self.ws, source=self.src)
        cli.update(self.src, self.idx)

    def tearDown(self):
        self.tmp.cleanup()

    def test_read_offset_docs_and_midline_non_destructive_warning(self):
        # 1. MCP schema, CLI help, and WORKSPACE_AGENTS all document byte offset vs path:LINE
        srv = Server(self.idx, self.ws, stdin=io.BytesIO(), stdout=io.BytesIO())
        read_tool = next(t for t in srv.allowed_tools() if t['name'] == 'read')
        off_desc = read_tool['inputSchema']['properties']['offset']['description']
        self.assertIn('byte offset', off_desc.lower())
        self.assertIn('continua_offset', off_desc)
        self.assertIn('path:LINE', off_desc)

        p = cli.parser()
        subparsers = next(a for a in p._actions if a.dest == 'command').choices
        read_help = subparsers['read'].format_help()
        explore_help = subparsers['explore'].format_help()
        self.assertIn('byte offset', read_help.lower())
        self.assertIn('path:LINE', read_help)
        self.assertNotIn('byte offset', explore_help.lower())

        agents_md = (self.ws / 'AGENTS.md').read_text(encoding='utf-8')
        self.assertIn('UTF-8 byte offset', agents_md)
        self.assertIn('path:LINE', agents_md)

        # 2. Manual mid-line `--offset` returns exact requested bytes AND emits non-destructive warning
        full_text = view.read(self.idx, ['guides/manual.md'], budget=50000, as_json=True)[0]['testo']
        mid_offset = 10  # inside "# Operations Manual\n"
        rec_mid = view.read(self.idx, ['guides/manual.md'], offset=mid_offset, as_json=True)[0]
        self.assertEqual(rec_mid['inizio_byte'], mid_offset)
        self.assertTrue(rec_mid['testo'].startswith(full_text[mid_offset:mid_offset + 20]))
        self.assertIn('offset_warning', rec_mid)
        self.assertIn('mid-line', rec_mid['offset_warning'])
        txt_mid = view.read(self.idx, ['guides/manual.md'], offset=mid_offset, as_json=False)
        self.assertIn('Note: --offset 10 is a UTF-8 byte offset and landed mid-line', txt_mid)

        # 3. Line-boundary offset (right after `\n`) emits NO warning
        nl_offset = full_text.encode('utf-8').index(b'\n') + 1
        rec_nl = view.read(self.idx, ['guides/manual.md'], offset=nl_offset, as_json=True)[0]
        self.assertNotIn('offset_warning', rec_nl)

        # 4. Normal multi-line continuation lands cleanly on line boundaries with exact reconstruction
        off, chunks = 0, []
        while True:
            page = view.read(self.idx, ['guides/manual.md'], budget=900, offset=off, as_json=True)[0]
            self.assertNotIn('offset_warning', page)
            chunks.append(page['testo'])
            off = page['continua_offset']
            if off is None:
                break
        self.assertEqual(''.join(chunks), full_text)

    def test_overview_facet_concise_coverage_full_override_and_census_index(self):
        # 1. Default facet view coverage is concise (counts only, no path dump)
        inv = overview.inventory(self.idx, 'names')
        stmt = inv['completeness']['statement']
        self.assertIn('10 not read', stmt)
        self.assertIn('2 with gaps', stmt)
        self.assertIn('Use --full for paths.', stmt)
        self.assertNotIn('legacy_00.doc', stmt)
        txt = overview.render(inv)
        self.assertNotIn('NOT READ:', txt)
        self.assertNotIn('legacy_00.doc', txt)

        # 2. `--full` / `--completo` expands full `NOT READ:` and `Read with gaps:` lists
        inv_full = overview.inventory(self.idx, 'names', full=True)
        txt_full = overview.render(inv_full)
        self.assertIn('NOT READ:', txt_full)
        self.assertIn('legacy_00.doc', txt_full)
        self.assertIn('legacy_09.doc', txt_full)
        self.assertIn('scan_01.pdf', txt_full)

        # 3. `census_scope_facet` index exists and is used by SQLite for scoped facet queries
        with connect(self.idx) as db:
            idx_row = db.execute(
                "SELECT sql FROM sqlite_master WHERE type='index' AND name='census_scope_facet'"
            ).fetchone()
            self.assertIsNotNone(idx_row)
            plan = ' '.join(
                str(r[3]) for r in db.execute(
                    "EXPLAIN QUERY PLAN SELECT key, value FROM census WHERE sid=1 AND facet='field'"
                )
            )
            self.assertIn('census_scope_facet', plan)


class S1ExplicitLinksHotReloadSinglePassAndShaCacheTests(unittest.TestCase):
    """S1.5: R2 explicit_links security, Role hot-reload, single-pass Client, SHA-256 LRU cache."""

    def setUp(self):
        common.clear_sha_cache()
        self.tmp = tempfile.TemporaryDirectory(prefix='synapse_s1_sec_')
        self.root = Path(self.tmp.name)
        self.src = self.root / 'docs'
        self.ws = self.root / 'ws'
        self.idx = self.ws / '_atlas'

        put(self.src / 'public' / 'returns.md', '# Returns Policy\n\nStandard items may be returned within 30 days.\n')
        put(self.src / 'public' / 'warranty.md', '# Warranty Rules\n\nDefective appliances are covered for 24 months.\n')
        put(self.src / 'public' / 'shipping.md', '# Shipping Info\n\nExpress delivery completes within 48 hours.\n')
        put(self.src / 'internal' / 'secret.md', '# Secret Escalation\n\nTOPSECRET_CODE_99 overrides standard policy.\n')

        workspace.init_workspace(self.ws, source=self.src)
        cli.update(self.src, self.idx)

        with connect(self.idx) as db:
            def _ref(path):
                row = db.execute(
                    "SELECT n.id FROM nodes n JOIN sources s ON s.id=n.sid WHERE n.kind='passage' AND s.path=? LIMIT 1",
                    (path,),
                ).fetchone()
                return reference(db, row['id'])
            self.ref_ret = _ref('public/returns.md')
            self.ref_war = _ref('public/warranty.md')
            self.ref_shp = _ref('public/shipping.md')
            self.ref_sec = _ref('internal/secret.md')

        roles.init_role(
            self.idx, 'customer', preset='external',
            exclude=['internal/**'], voice='Friendly customer voice.', author='Owner',
        )
        roles.init_role(
            self.idx, 'operator', preset='team',
            exclude=['internal/**'], voice='Concise operator voice.', author='Owner',
        )

    def tearDown(self):
        common.clear_sha_cache()
        self.tmp.cleanup()

    def test_r2_explicit_links_security_and_sanitization(self):
        # Verify preset default & generated TOML include `explicit_links = "visible_only"`
        cust_toml = (self.ws / 'roles' / 'customer.toml').read_text(encoding='utf-8')
        self.assertIn('explicit_links = "visible_only"', cust_toml)
        cust = roles.load_role(self.idx, 'customer')
        self.assertEqual(cust.exposure['explicit_links'], 'visible_only')
        self.assertIs(cust.exposure['notes'], False)

        # Legacy TOML without `explicit_links` also defaults to `visible_only`
        legacy_toml = '\n'.join(ln for ln in cust_toml.splitlines() if not ln.startswith('explicit_links')) + '\n'
        _bump_file(self.ws / 'roles' / 'customer.toml', legacy_toml)
        self.assertEqual(roles.load_role(self.idx, 'customer').exposure['explicit_links'], 'visible_only')

        # 1. Confirmed structural link between two public docs with secret canaries in title/body
        n_struct = memory.add_note(
            self.idx,
            'SECRET_BODY_CANARY_42: internal remark explaining why warranty overrides return.',
            title='SECRET_TITLE_CANARY_42',
            sources=[self.ref_ret], targets=[self.ref_war],
            author='Owner', status='confirmed', kind='eccezione_deroga',
        )['note_id']
        # 2. Proposed structural link -> MUST stay hidden when notes=False
        memory.add_note(
            self.idx, 'Proposed link should stay hidden.', title='PROPOSED_CANARY',
            sources=[self.ref_ret], targets=[self.ref_shp],
            author='agent', status='proposed', kind='prerequisito_vincolo',
        )
        # 3. Confirmed NON-structural links (`correzione_agente`, `appunto_condiviso`) -> MUST stay hidden
        for bad_kind in ('correzione_agente', 'appunto_condiviso'):
            memory.add_note(
                self.idx, f'BADKIND_BODY_{bad_kind}', title=f'BADKIND_TITLE_{bad_kind}',
                sources=[self.ref_ret], targets=[self.ref_shp],
                author='Owner', status='confirmed', kind=bad_kind,
            )
        # 4. Confirmed structural link to HIDDEN internal doc -> MUST stay hidden
        memory.add_note(
            self.idx, 'INTERNAL_TARGET_CANARY', title='INTERNAL_TITLE_CANARY',
            sources=[self.ref_ret], targets=[self.ref_sec],
            author='Owner', status='confirmed', kind='eccezione_deroga',
        )

        rel_ext = memory.related(self.idx, [self.ref_ret], limit=20, role=roles.load_role(self.idx, 'customer'))
        payload_str = json.dumps(rel_ext)
        # Zero leakage of note title, note body, proposed/non-structural notes, or internal docs
        for canary in ('SECRET_BODY_CANARY_42', 'SECRET_TITLE_CANARY_42', 'PROPOSED_CANARY',
                       'BADKIND_BODY', 'BADKIND_TITLE', 'INTERNAL_TARGET_CANARY', 'internal/secret.md'):
            self.assertNotIn(canary, payload_str)

        explicit_items = [it for it in rel_ext['items'] if it.get('origin') == 'explicit']
        self.assertEqual(len(explicit_items), 1)
        edge = explicit_items[0]
        self.assertEqual(edge['kind'], 'eccezione_deroga')
        self.assertEqual(edge['path'], 'public/warranty.md')
        self.assertIsNone(edge['note_id'])  # never leak hidden internal note_id
        self.assertIn('Warranty Rules', edge['anchor'])
        self.assertIn('Defective appliances are covered for 24 months', edge['cue'])

        # 5. All 5 structural kinds work when confirmed between visible endpoints
        for skind in ('prerequisito_vincolo', 'biforcazione_caso', 'ambito_applicazione', 'sostituzione_versione'):
            memory.add_note(
                self.idx, f'CANARY_BODY_{skind}', title=f'CANARY_TITLE_{skind}',
                sources=[self.ref_war], targets=[self.ref_shp],
                author='Owner', status='confirmed', kind=skind,
            )
        rel_all_struct = memory.related(self.idx, [self.ref_war], limit=20, role=roles.load_role(self.idx, 'customer'))
        exp_kinds = {it['kind'] for it in rel_all_struct['items'] if it.get('origin') == 'explicit'}
        self.assertEqual(exp_kinds, {'prerequisito_vincolo', 'biforcazione_caso', 'ambito_applicazione', 'sostituzione_versione'})
        self.assertNotIn('CANARY_BODY_', json.dumps(rel_all_struct))
        self.assertNotIn('CANARY_TITLE_', json.dumps(rel_all_struct))

        # 6. `team` role (`notes = "visible_only"`) gets full metadata on fully visible note
        rel_team = memory.related(self.idx, [self.ref_ret], limit=20, role=roles.load_role(self.idx, 'operator'))
        team_edge = next(it for it in rel_team['items'] if it.get('origin') == 'explicit' and it['path'] == 'public/warranty.md')
        self.assertEqual(team_edge['note_id'], n_struct)
        self.assertEqual(team_edge['anchor'], 'SECRET_TITLE_CANARY_42')
        self.assertIn('SECRET_BODY_CANARY_42', team_edge['cue'])

        # 7. Explicit `explicit_links = false` disables all explicit links for `external`
        _bump_file(self.ws / 'roles' / 'customer.toml', legacy_toml.replace('[exposure]\n', '[exposure]\nexplicit_links = false\n'))
        rel_off = memory.related(self.idx, [self.ref_ret], limit=20, role=roles.load_role(self.idx, 'customer'))
        self.assertEqual([it for it in rel_off['items'] if it.get('origin') == 'explicit'], [])

        # 8. A disallowed manual_edge (score=100) must NOT shadow an underlying `dependencies` edge on the same (dst, kind)
        with connect(self.idx, write=True) as db:
            src_id = db.execute("SELECT n.id FROM nodes n JOIN sources s ON s.id=n.sid WHERE n.kind='passage' AND s.path='public/returns.md' LIMIT 1").fetchone()[0]
            dst_id = db.execute("SELECT n.id FROM nodes n JOIN sources s ON s.id=n.sid WHERE n.kind='passage' AND s.path='public/shipping.md' LIMIT 1").fetchone()[0]
            db.execute(
                'INSERT OR REPLACE INTO dependencies(src,dst,kind,anchor,cue,score,relation,origin,evidence) '
                'VALUES(?,?,?,?,?,?,?,?,?)',
                (src_id, dst_id, 'prerequisito_vincolo', 'shipping rule', 'Express delivery prerequisite.', 50.0, 'precondition', 'reference', '{}'),
            )
            db.commit()
        rel_unshadowed = memory.related(self.idx, [self.ref_ret], limit=20, role=roles.load_role(self.idx, 'customer'))
        self.assertTrue(
            any(it.get('origin') == 'reference' and it.get('path') == 'public/shipping.md' and it.get('kind') == 'prerequisito_vincolo'
                for it in rel_unshadowed['items'])
        )

    def test_role_hot_reload_cache_and_escalation_guard_in_client_and_mcp(self):
        role_file = self.ws / 'roles' / 'customer.toml'
        orig_toml = role_file.read_text(encoding='utf-8')

        kb = client_mod.SynapseClient(self.ws, role='customer')
        srv = Server(self.idx, self.ws, stdin=io.BytesIO(), stdout=io.BytesIO(), role_name='customer')

        # 1. Unchanged TOML hits (mtime_ns, size) cache -> zero load_role re-parses
        with mock.patch.object(roles, 'load_role', wraps=roles.load_role) as spy_load:
            self.assertIn('Friendly customer voice.', kb.system_guidance())
            self.assertIn('Friendly customer voice.', kb.system_guidance())
            _rpc(srv, 'tools/list', {}, 1)
            _rpc(srv, 'tools/list', {}, 2)
            self.assertEqual(spy_load.call_count, 0)

        # 2. Live TOML edit (voice + exclude + notes exposure) reloads automatically without restart
        updated_toml = orig_toml.replace('Friendly customer voice.', 'Updated live support voice.').replace(
            'exclude = ["internal/**"]', 'exclude = ["internal/**", "public/shipping.md"]'
        ).replace('notes = false', 'notes = "visible_only"')
        _bump_file(role_file, updated_toml)

        self.assertIn('Updated live support voice.', kb.system_guidance())
        self.assertEqual(kb.search('Express delivery 48 hours', as_json=True)['risultati'], [])
        init_res = _rpc(srv, 'initialize', {}, 3)
        self.assertIn('Updated live support voice.', init_res['result']['instructions'])
        tools_after = {t['name'] for t in _rpc(srv, 'tools/list', {}, 4)['result']['tools']}
        self.assertIn('notes', tools_after)
        res_after = [r['uri'] for r in _rpc(srv, 'resources/list', {}, 5)['result']['resources']]
        self.assertIn('synapse://notes', res_after)
        # Disallowed shipping.md via tool call reflects updated exclude immediately
        ship_call = _rpc(srv, 'tools/call', {'name': 'search', 'arguments': {'query': 'Express delivery 48 hours'}}, 6)
        self.assertEqual(ship_call['result']['structuredContent']['risultati'], [])

        # 3. Attempted escalation `readonly -> admin` is STRICTLY REFUSED in both Client and MCP Server
        escalated_toml = orig_toml.replace('permission = "readonly"', 'permission = "admin"')
        _bump_file(role_file, escalated_toml)
        self.assertTrue(kb.is_readonly)
        with self.assertRaises(AtlasError) as ctx:
            kb.search('Returns')
        self.assertIn('escalate', str(ctx.exception))
        bad_list = _rpc(srv, 'tools/list', {}, 7)
        self.assertIn('error', bad_list)
        self.assertIn('escalate', bad_list['error']['message'])
        bad_call = _rpc(srv, 'tools/call', {'name': 'consult', 'arguments': {'query': 'Returns'}}, 8)
        self.assertTrue(bad_call['result']['isError'])

        # 4. Attempted role name change inside TOML is refused (role_name stays fixed)
        renamed_toml = orig_toml.replace('name = "customer"', 'name = "other"')
        _bump_file(role_file, renamed_toml)
        with self.assertRaises(AtlasError):
            _ = kb.role
        self.assertEqual(kb.role_name, 'customer')

        # 5. Corrupt TOML fails closed cleanly and self-heals when valid TOML is restored
        _bump_file(role_file, 'permission = [broken toml')
        with self.assertRaises(AtlasError):
            _ = kb.role
        self.assertIn('error', _rpc(srv, 'tools/list', {}, 9))
        _bump_file(role_file, orig_toml)
        self.assertIn('Friendly customer voice.', kb.system_guidance())
        self.assertIn('result', _rpc(srv, 'tools/list', {}, 10))

        # 6. Deleting roles/customer.toml fails closed (NEVER falls back to admin!)
        role_file.unlink()
        with self.assertRaises(AtlasError):
            kb.status()
        self.assertIn('error', _rpc(srv, 'resources/list', {}, 11))

    def test_single_pass_synapse_client_search_and_read(self):
        # Enable telemetry so logging runs on the same single pass
        toml_path = self.ws / 'atlas.toml'
        toml_path.write_text(toml_path.read_text(encoding='utf-8') + '\n[telemetry]\nenabled = true\n', encoding='utf-8')
        kb = client_mod.SynapseClient(self.ws, session_id='single-pass-sess')

        with mock.patch.object(view, 'find', wraps=view.find) as spy_find:
            text_search = kb.search('Standard items returned 30 days', as_json=False)
            self.assertEqual(spy_find.call_count, 1)
            self.assertIsInstance(text_search, str)
            self.assertIn('public/returns.md', text_search)

        with mock.patch.object(view, 'read', wraps=view.read) as spy_read:
            text_read = kb.read(['public/returns.md'], as_json=False)
            self.assertEqual(spy_read.call_count, 1)
            self.assertIsInstance(text_read, str)
            self.assertIn('Standard items may be returned', text_read)

        usage = telemetry.read_usage(self.idx)
        cmds = {r['command'] for r in usage if r['session_id'] == 'single-pass-sess'}
        self.assertEqual(cmds, {'search', 'read'})

    def test_sha256_lru_cache_in_related_and_uncached_verify_true_in_read(self):
        # Add an explicit link so memory.related verifies both source and destination files
        memory.add_note(
            self.idx, 'Warranty link.', title='Link',
            sources=[self.ref_ret], targets=[self.ref_war],
            author='Owner', status='confirmed', kind='eccezione_deroga',
        )
        common.clear_sha_cache()

        with mock.patch.object(common, 'sha_file', wraps=common.sha_file) as spy_sha:
            r1 = memory.related(self.idx, [self.ref_ret], limit=6)
            first_calls = spy_sha.call_count
            self.assertGreaterEqual(first_calls, 2)  # hashed returns.md + warranty.md once each
            r2 = memory.related(self.idx, [self.ref_ret], limit=6)
            r3 = memory.related(self.idx, [self.ref_ret], limit=6)
            # Zero additional disk hashes while (path, size, mtime_ns) are unchanged!
            self.assertEqual(spy_sha.call_count, first_calls)
            self.assertEqual(r1['items'], r2['items'])
            self.assertEqual(r1['items'], r3['items'])

        # Same-size, same-mtime modification MUST STILL be detected by explicit `read(..., verify=True)`!
        ret_path = self.src / 'public' / 'returns.md'
        orig_text = ret_path.read_text(encoding='utf-8')
        st = ret_path.stat()
        tampered = orig_text.replace('30 days', '99 days')
        self.assertEqual(len(tampered.encode('utf-8')), len(orig_text.encode('utf-8')))
        ret_path.write_text(tampered, encoding='utf-8')
        os.utime(ret_path, ns=(st.st_atime_ns, st.st_mtime_ns))

        with self.assertRaises(AtlasError):
            view.read(self.idx, ['public/returns.md'], verify=True)


if __name__ == '__main__':
    unittest.main()
