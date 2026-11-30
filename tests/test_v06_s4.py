"""v0.6 Step 4 (S4) tests: telemetry.sqlite (WAL, R6), events filters, bridge --lint, --seed-glossary, and atlas eval."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import contextlib
from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from atlas_core import (
    bridges,
    calibrate,
    cli,
    client as client_mod,
    evals,
    events,
    memory,
    roles,
    telemetry,
    workspace,
)
from atlas_core.common import AtlasError
from atlas_core.index import build, connect, reference
from atlas_core.mcp_server import Server


def _run_cli(argv):
    args = cli.parser().parse_args(argv)
    return cli.run(args)


def _run_main(argv):
    out_buf, err_buf = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
        code = cli.main(argv)
    return code, out_buf.getvalue(), err_buf.getvalue()


def _rpc(srv, method, params=None, ident=1):
    buf = srv.stdout
    pos = buf.tell()
    srv.handle({'jsonrpc': '2.0', 'id': ident, 'method': method, 'params': params or {}})
    buf.seek(pos)
    return json.loads(buf.readline().decode('utf-8'))


class V06Step4Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.src = self.root / 'docs'
        (self.src / 'public').mkdir(parents=True)
        (self.src / 'internal').mkdir(parents=True)
        (self.src / 'catalog').mkdir(parents=True)
        (self.src / 'Backup').mkdir(parents=True)

        (self.src / 'public' / 'materials.md').write_text(
            '# Building Materials\n\n'
            '## Plasterboard Panels\n\n'
            'Standard gypsum plasterboard panels follow the Service Level Agreement (SLA) for warehouse dispatch '
            'and require Documento Unico di Regolarità Contributiva (DURC) verification for trade contractors.\n\n'
            '## Tax and Returns\n\n'
            'Invoices include Imposta sul Valore Aggiunto (IVA) and RMA (Return Merchandise Authorization) codes.\n',
            encoding='utf-8',
        )
        (self.src / 'public' / 'exceptions.md').write_text(
            '# Special Exceptions\n\n'
            '## Wet Area Derogation\n\n'
            'In wet rooms, standard plasterboard panels must be replaced by green moisture-resistant hydroboard.\n',
            encoding='utf-8',
        )
        (self.src / 'internal' / 'secret.md').write_text(
            '# Internal Margins\n\n'
            '## Supervisor Code\n\n'
            'INTERNAL_CANARY_S4: supervisor margin override 42%.\n',
            encoding='utf-8',
        )
        # Snapshot decoy inside Backup/ for glossary exclusion check
        (self.src / 'Backup' / 'old_notes.md').write_text(
            '# Old Snapshot\n\n'
            'Legacy Backup Only Term (BOT) should never be seeded from snapshots.\n',
            encoding='utf-8',
        )

        # Extra live files so df > 5% vs <= 5% has clean passage counts (~22 live passages)
        for i in range(1, 18):
            extra_word = 'commonword' if i <= 5 else f'raretopic{i}'
            (self.src / 'public' / f'guide_{i:02d}.md').write_text(
                f'# Operational Note {i:02d}\n\n'
                f'Procedure {i:02d} references {extra_word} and unique marker itemcode_{i:02d}.\n',
                encoding='utf-8',
            )

        # Streaming table (220 rows)
        rows = ['sku,name,category,department,price']
        for i in range(1, 221):
            dept = 'BATHROOM' if i <= 110 else 'DRYWALL'
            cat = 'Shower Trays' if i <= 110 else 'Gypsum Boards'
            rows.append(f'SKU{i:05d},Model {cat} {i},{cat},{dept},{30 + i}.00')
        (self.src / 'catalog' / 'products.csv').write_text('\n'.join(rows) + '\n', encoding='utf-8')

        self.work = workspace.init_workspace(self.root / 'ws', source=self.src)
        self.index = self.work / '_atlas'
        cli.update(self.src, self.index)

        roles.init_role(
            self.index, 'customer', preset='external',
            exclude=['internal/**'],
            voice='Helpful customer agent.',
            author='Owner',
        )
        roles.init_role(
            self.index, 'operator', preset='team',
            exclude=['internal/**'],
            voice='Internal operator.',
            author='Owner',
        )

    def tearDown(self):
        self.tmp.cleanup()

    def _set_telemetry_toml(self, block: str):
        p = self.work / 'atlas.toml'
        base = p.read_text(encoding='utf-8').split('\n[telemetry]')[0]
        p.write_text(base + '\n[telemetry]\n' + block.strip() + '\n', encoding='utf-8')

    # --- S4.1: WAL concurrency, R6 opt-in, legacy migration, errors, model, stats, events filters ---

    def test_s41_wal_concurrent_writes_and_schema(self):
        self._set_telemetry_toml('enabled = true\nmax_entries = 10000\nmax_days = 90')

        def worker(i: int):
            telemetry.record_usage(
                self.index,
                command='search',
                role='customer' if i % 2 == 0 else 'operator',
                session_id=f'conc-{i % 4}',
                model='gemini-2.5-flash' if i % 2 == 0 else 'claude-sonnet',
                query=f'plasterboard concurrent {i}',
                hit_count=1 if i % 3 else 0,
                conjunctive_hits=1 if i % 3 else 0,
                bridges=[{'id': 1, 'via': 'bridge #1'}],
                ms=12.5 + i,
            )
            if i % 5 == 0:
                telemetry.record_error(
                    self.index,
                    command='search',
                    error_kind='AtlasError',
                    message=f'Bad ref for user{i}@example.com',
                    role='customer',
                    session_id=f'conc-{i % 4}',
                )
            if i < 4:
                telemetry.add_flag(
                    self.index,
                    reason='wrong_answer' if i % 2 == 0 else 'escalated',
                    topic=f'concurrent flag {i}',
                    session_id=f'flag-s-{i}',
                )

        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(worker, range(30)))

        self.assertTrue((self.index / 'telemetry.sqlite').is_file())
        self.assertFalse((self.index / '.telemetry.lock').exists())

        with telemetry.connect_telemetry(self.index, write=False) as tdb:
            mode = tdb.execute('PRAGMA journal_mode').fetchone()[0].lower()
            self.assertEqual(mode, 'wal')
            tables_found = {
                r[0] for r in tdb.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                ).fetchall()
            }
            self.assertEqual(tables_found, {'queries', 'errors', 'review_queue'})

        usage = telemetry.read_usage(self.index)
        errs = telemetry.read_errors(self.index)
        q_items = telemetry.read_review_queue(self.index)
        self.assertEqual(len(usage), 30)
        self.assertEqual(len(errs), 6)
        self.assertTrue(all('[EMAIL]' in e['message_redacted'] and '@' not in e['message_redacted'] for e in errs))
        self.assertTrue(any(q['reason'] == 'wrong_answer' for q in q_items))
        self.assertTrue(any(q['reason'] == 'escalated' for q in q_items))
        self.assertEqual(usage[0]['bridges'], [{'id': 1, 'via': 'bridge #1'}])

    def test_s41_opt_in_r6_zero_writes_and_log_errors_only_mode(self):
        # 1. Opt-out workspace: reads, errors across CLI/MCP/Client, and stats create ZERO telemetry files
        _run_cli(['consult', 'plasterboard', '--workspace', str(self.work)])
        _run_cli(['search', 'gypsum', '--workspace', str(self.work)])
        _run_cli(['calibrate', 'stats', '--workspace', str(self.work), '--json'])
        _run_cli(['calibrate', 'queue', '--workspace', str(self.work), '--json'])

        code, _, _ = _run_main(['read', 'nonexistent_doc.md', '--workspace', str(self.work)])
        self.assertEqual(code, 2)

        srv = Server(self.index, self.work, stdin=io.BytesIO(), stdout=io.BytesIO(), role_name='customer')
        r_err = _rpc(srv, 'tools/call', {'name': 'annotate', 'arguments': {'text': 'forbidden'}}, 1)
        self.assertTrue(r_err['result']['isError'])

        kb = client_mod.SynapseClient(self.work, role='customer')
        with self.assertRaises(AtlasError):
            kb.call_tool('read', {'references': ['missing_ref.md']})

        self.assertFalse((self.index / 'telemetry.sqlite').exists())
        self.assertFalse((self.index / '.telemetry.lock').exists())

        # Bare index read-only check
        bare = self.root / 'bare_r6'
        build(self.src, output=bare)
        _run_cli(['search', 'plasterboard', '--indice', str(bare)])
        self.assertFalse((bare / 'telemetry.sqlite').exists())

        # 2. `flag` / `flag_for_review` still works with telemetry off (including wrong_answer & escalated)
        r_flag = _rpc(srv, 'tools/call', {
            'name': 'flag_for_review',
            'arguments': {'reason': 'escalated', 'topic': 'Needs supervisor review'},
        }, 2)
        self.assertFalse(r_flag['result']['isError'])
        self.assertEqual(r_flag['result']['structuredContent']['reason'], 'escalated')
        self.assertEqual(telemetry.read_usage(self.index), [])
        self.assertEqual(telemetry.read_errors(self.index), [])
        self.assertEqual(len(telemetry.read_review_queue(self.index)), 1)

        # 3. `log_errors = true` with `enabled = false`: logs errors ONLY, zero query rows
        self._set_telemetry_toml('enabled = false\nlog_errors = true')
        _run_cli(['consult', 'plasterboard', '--workspace', str(self.work)])
        self.assertEqual(telemetry.read_usage(self.index), [])

        code2, _, _ = _run_main([
            'read', 'missing mario.rossi@example.com RSSMRA85M01H501Z',
            '--workspace', str(self.work), '--session', 'err-s1',
        ])
        self.assertEqual(code2, 2)
        errs = telemetry.read_errors(self.index)
        self.assertEqual(len(errs), 1)
        self.assertEqual(errs[0]['command'], 'leggi')
        self.assertIn('[EMAIL]', errs[0]['message_redacted'])
        self.assertIn('[TAX_ID]', errs[0]['message_redacted'])
        self.assertNotIn('mario.rossi@example.com', errs[0]['message_redacted'])
        self.assertNotIn('RSSMRA85M01H501Z', errs[0]['message_redacted'])
        self.assertEqual(telemetry.read_usage(self.index), [])

    def test_s41_legacy_jsonl_one_time_idempotent_migration(self):
        now_ts = datetime.now(timezone.utc).isoformat(timespec='seconds')
        (self.index / 'usage.jsonl').write_text(
            json.dumps({
                'ts': now_ts, 'session_id': 'leg-1', 'role': 'customer',
                'command': 'consult', 'query_redacted': 'legacy drywall',
                'filters_redacted': {'scope': 'public'}, 'hit_count': 2,
                'conjunctive_hits': 2, 'outside_filter_hits': 0, 'ms': 19.5, 'refs_read': ['n1-abcd'],
            }) + '\n' +
            json.dumps({
                'ts': now_ts, 'session_id': 'leg-2', 'role': 'admin',
                'command': 'search', 'query_redacted': 'legacy zero',
                'filters_redacted': {}, 'hit_count': 0, 'conjunctive_hits': 0,
                'outside_filter_hits': 0, 'ms': 8.0, 'refs_read': [],
            }) + '\n',
            encoding='utf-8',
        )
        (self.index / 'review_queue.jsonl').write_text(
            json.dumps({
                'id': 'rq-open01', 'type': 'flag', 'ts': now_ts, 'session_id': 'leg-1',
                'role': 'customer', 'source': 'flag_for_review', 'trust': 'untrusted_external',
                'reason': 'missing_info', 'topic': 'open legacy item', 'note': 'still open',
                'query_redacted': 'open legacy item', 'filters_redacted': {}, 'cited_refs': [],
                'status': 'open',
            }) + '\n' +
            json.dumps({
                'id': 'rq-closed01', 'type': 'flag', 'ts': now_ts, 'session_id': 'leg-1',
                'role': 'customer', 'source': 'manual_flag', 'trust': 'untrusted_external',
                'reason': 'other', 'topic': 'closed legacy item', 'note': '',
                'query_redacted': 'closed legacy item', 'filters_redacted': {}, 'cited_refs': [],
                'status': 'open',
            }) + '\n' +
            json.dumps({
                'type': 'resolution', 'target_id': 'rq-closed01', 'status': 'resolved',
                'author': 'Owner', 'ts': now_ts,
            }) + '\n',
            encoding='utf-8',
        )

        # First read triggers one-time auto-migration into telemetry.sqlite
        usage1 = telemetry.read_usage(self.index)
        self.assertTrue((self.index / 'telemetry.sqlite').is_file())
        self.assertEqual(len(usage1), 2)
        self.assertEqual(usage1[0]['query_redacted'], 'legacy drywall')

        open_q = telemetry.read_review_queue(self.index, include_closed=False)
        all_q = telemetry.read_review_queue(self.index, include_closed=True)
        self.assertEqual([q['id'] for q in open_q], ['rq-open01'])
        self.assertEqual(len(all_q), 2)
        closed_rec = next(q for q in all_q if q['id'] == 'rq-closed01')
        self.assertEqual(closed_rec['status'], 'resolved')
        self.assertEqual(closed_rec['resolved_by'], 'Owner')

        # Calling migrate_legacy / read_usage / record_usage again MUST NOT duplicate legacy rows
        telemetry.migrate_legacy(self.index)
        self._set_telemetry_toml('enabled = true')
        telemetry.record_usage(self.index, command='search', query='post migration', hit_count=1)
        usage2 = telemetry.read_usage(self.index)
        self.assertEqual(len(usage2), 3)

    def test_s41_model_errors_calibrate_stats_and_events_filters(self):
        self._set_telemetry_toml('enabled = true')

        # CLI with --model, env SYNAPSE_MODEL, SynapseClient(model=...), MCP Server(model=...)
        _run_cli([
            'consult', 'plasterboard', '--workspace', str(self.work),
            '--role', 'customer', '--session', 'st-1', '--model', 'gemini-2.5-flash',
        ])
        with mock.patch.dict(os.environ, {'SYNAPSE_MODEL': 'env-model-v1'}):
            _run_cli([
                'search', 'zxqvbnm nonexistenttoken', '--workspace', str(self.work),
                '--role', 'customer', '--session', 'st-1',
            ])

        kb = client_mod.SynapseClient(self.work, role='operator', session_id='st-2', model='claude-sonnet')
        kb.call_tool('consult', {'query': 'hydroboard'})
        with self.assertRaises(AtlasError):
            kb.call_tool('read', {'references': ['bad ref alice@example.org']})

        srv = Server(self.index, self.work, stdin=io.BytesIO(), stdout=io.BytesIO(), role_name='customer', model='gpt-4o-mini')
        _rpc(srv, 'tools/call', {'name': 'consult', 'arguments': {'query': 'plasterboard'}}, 1)
        _rpc(srv, 'tools/call', {'name': 'read', 'arguments': {'references': ['missing phone +39 333 987 6543']}}, 2)

        # Inject an old query (45 days ago) to verify `--days 30` window filter
        old_ts = (datetime.now(timezone.utc) - timedelta(days=45)).isoformat(timespec='seconds')
        with telemetry.connect_telemetry(self.index, write=True) as tdb:
            tdb.execute(
                "INSERT INTO queries(ts,session_id,role,model,command,query_redacted,hit_count,ms) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (old_ts, 'old-sess', 'admin', 'old-model', 'search', 'ancient query', 0, 999.0),
            )
            tdb.commit()

        # Verify PII-redacted errors captured from Client + MCP
        errs = telemetry.read_errors(self.index)
        self.assertEqual(len(errs), 2)
        self.assertTrue(any('[EMAIL]' in e['message_redacted'] for e in errs))
        self.assertTrue(any('[PHONE]' in e['message_redacted'] for e in errs))

        # `calibrate stats` is admin-only
        with self.assertRaises(AtlasError):
            _run_cli(['calibrate', 'stats', '--workspace', str(self.work), '--role', 'customer'])

        st_role = _run_cli(['calibrate', 'stats', '--days', '30', '--by', 'role', '--workspace', str(self.work), '--json'])
        self.assertEqual(st_role['queries'], 4)  # old-sess (45d ago) excluded
        self.assertEqual(st_role['sessions'], 3)
        self.assertEqual(st_role['zero_hit_queries'], 1)
        self.assertEqual(st_role['zero_hit_rate'], 0.25)
        self.assertEqual(st_role['errors'], 2)
        self.assertGreaterEqual(st_role['latency_ms']['p95'], st_role['latency_ms']['p50'])
        by_role = {b['group']: b for b in st_role['breakdown']}
        self.assertIn('customer', by_role)
        self.assertIn('operator', by_role)
        self.assertEqual(by_role['customer']['queries'], 3)
        self.assertEqual(by_role['operator']['queries'], 1)

        st_model = _run_cli(['calibrate', 'stats', '--days', '30', '--by', 'model', '--workspace', str(self.work), '--json'])
        models = {b['group'] for b in st_model['breakdown']}
        self.assertEqual(models, {'gemini-2.5-flash', 'env-model-v1', 'claude-sonnet', 'gpt-4o-mini'})

        st_cmd_txt = _run_cli(['calibra', 'statistiche', '--giorni', '30', '--per', 'command', '--workspace', str(self.work)])
        self.assertIn('Breakdown by `command`', st_cmd_txt)
        self.assertIn('consult:', st_cmd_txt)

        # `events --days N --kind KIND` + unbroken `--verify`
        bridges.add_bridge(self.index, 'event bridge test', 'terms', 'plasterboard', author='Owner', status='confirmed')
        ev_all = _run_cli(['events', '--workspace', str(self.work), '--json'])
        ev_kind = _run_cli(['events', '--kind', 'bridge_added', '--workspace', str(self.work), '--json'])
        self.assertTrue(ev_kind['events'])
        self.assertTrue(all(e['kind'] == 'bridge_added' for e in ev_kind['events']))
        self.assertLess(len(ev_kind['events']), len(ev_all['events']))

        ev_days = _run_cli(['events', '--days', '7', '--kind', 'bridge_added', '--workspace', str(self.work), '--json'])
        self.assertEqual(len(ev_days['events']), len(ev_kind['events']))

        # Re-backdate one fresh event cleanly? Better: verify a valid hash chain with an older event!
        # Let's build a small separate index where we verify `--days` drops an older valid-chained event while `--verify` stays intact!
        ev_idx = self.root / 'ev_idx'
        build(self.src, output=ev_idx)
        with connect(ev_idx, write=True) as db:
            old_ev_ts = (datetime.now(timezone.utc) - timedelta(days=40)).isoformat(timespec='seconds')
            # Rewrite seq 1 timestamp and recompute the whole chain validly to simulate an aged workspace
            rows_ev = db.execute('SELECT * FROM events ORDER BY seq').fetchall()
            prev = ''
            for idx_i, r in enumerate(rows_ev):
                ts_val = old_ev_ts if idx_i == 0 else r['ts']
                h = events._digest(prev, ts_val, r['actor'], r['kind'], r['payload'])
                db.execute('UPDATE events SET ts=?, prev=?, hash=? WHERE seq=?', (ts_val, prev, h, r['seq']))
                prev = h
            db.commit()
        self.assertTrue(events.verify(ev_idx)['intact'])
        all_ev = events.read(ev_idx, 0, 200)['events']
        recent_ev = events.read(ev_idx, 0, 200, days=7)['events']
        self.assertEqual(len(recent_ev), len(all_ev) - 1)
        self.assertTrue(events.verify(self.index)['intact'])

        # MCP `events` tool supports `days` and `kind` filters
        srv_admin = Server(self.index, self.work, stdin=io.BytesIO(), stdout=io.BytesIO())
        r_ev = _rpc(srv_admin, 'tools/call', {'name': 'events', 'arguments': {'days': 7, 'kind': 'bridge_added'}}, 10)
        self.assertFalse(r_ev['result']['isError'])
        ev_sc = r_ev['result']['structuredContent']['events']
        self.assertTrue(ev_sc and all(e['kind'] == 'bridge_added' for e in ev_sc))

    # --- S4.2: bridge --lint & calibrate inspect --seed-glossary ---

    def test_s42_bridge_lint_and_calibrate_integration(self):
        # High-df single-word trigger: `commonword` appears in 5/20+ live passages (> 20% > 5% threshold)
        b_high = bridges.add_bridge(
            self.index, 'commonword', 'terms', 'plasterboard', status='confirmed', author='Owner',
        )
        # Phrase collision across overlapping roles (`*` vs `customer`) with case/diacritic variance
        b_col1 = bridges.add_bridge(
            self.index, 'Reso Merce', 'path', 'public/materials.md', role_scope='*', status='confirmed', author='Owner',
        )
        b_col2 = bridges.add_bridge(
            self.index, 'reso merce', 'path', 'public/exceptions.md', role_scope='customer', status='proposed', author='agent',
        )
        # Same phrase on DISJOINT roles (`customer` vs `operator`) -> NOT a collision
        b_disj1 = bridges.add_bridge(
            self.index, 'disjoint term', 'path', 'public/materials.md', role_scope='customer', status='confirmed', author='Owner',
        )
        b_disj2 = bridges.add_bridge(
            self.index, 'disjoint term', 'path', 'public/exceptions.md', role_scope='operator', status='confirmed', author='Owner',
        )
        # Clean low-df multi-word bridge with table_filter dry-run hits
        b_clean = bridges.add_bridge(
            self.index, 'wet room hydro', 'table_filter', 'products:department=DRYWALL', status='confirmed', author='Owner',
        )

        lint = _run_cli(['bridge', '--lint', '--workspace', str(self.work), '--json'])
        by_id = {b['id']: b for b in lint['bridges']}

        # High-df single-word warning detected
        w_high = [w for w in by_id[b_high['id']]['warnings'] if w['kind'] == 'high_df_single_word']
        self.assertEqual(len(w_high), 1)
        self.assertGreater(w_high[0]['df_ratio'], 0.05)
        self.assertGreater(by_id[b_high['id']]['dry_run_hits'], 0)

        # Collision detected between b_col1 and b_col2
        self.assertTrue(any(w['kind'] == 'phrase_collision' and w['colliding_bridge_id'] == b_col2['id']
                            for w in by_id[b_col1['id']]['warnings']))
        self.assertTrue(any(w['kind'] == 'phrase_collision' and w['colliding_bridge_id'] == b_col1['id']
                            for w in by_id[b_col2['id']]['warnings']))

        # Disjoint roles do NOT collide
        self.assertEqual(by_id[b_disj1['id']]['warnings'], [])
        self.assertEqual(by_id[b_disj2['id']]['warnings'], [])

        # Table filter dry-run hits exact (110 DRYWALL rows) and 0 warnings
        self.assertEqual(by_id[b_clean['id']]['dry_run_hits'], 110)
        self.assertEqual(by_id[b_clean['id']]['warnings'], [])

        # Text output renders cleanly
        lint_txt = _run_cli(['ponte', '--lint', '--workspace', str(self.work)])
        self.assertIn('high_df_single_word', lint_txt)
        self.assertIn('phrase_collision', lint_txt)
        self.assertIn('dry_run_hits=110', lint_txt)

        # `calibrate inspect` integrates lint warnings for both confirmed (`bridge_lint`) and proposed (`bridge_confirm`) bridges
        insp = _run_cli(['calibrate', 'inspect', '--workspace', str(self.work), '--json'])
        self.assertGreaterEqual(insp['stats']['bridge_lint_warnings'], 3)
        p_lint = [p for p in insp['proposals'] if p['kind'] == 'bridge_lint' and p['evidence']['bridge_id'] == b_high['id']]
        self.assertEqual(len(p_lint), 1)
        p_prop = [p for p in insp['proposals'] if p['kind'] == 'bridge_confirm' and p['evidence']['bridge_id'] == b_col2['id']]
        self.assertEqual(len(p_prop), 1)
        self.assertTrue(p_prop[0]['evidence'].get('lint_warnings'))
        md = (self.index / 'calibrazione.md').read_text(encoding='utf-8')
        self.assertIn('Lint warning', md)

    def test_s42_calibrate_inspect_seed_glossary_proposed_only(self):
        self.assertEqual(bridges.list_bridges(self.index), [])

        insp = _run_cli(['calibrate', 'inspect', '--seed-glossary', '--workspace', str(self.work), '--json'])
        g_props = [p for p in insp['proposals'] if p['kind'] == 'glossary_seed']
        acrs = {p['evidence']['acronym']: p for p in g_props}

        # Extracted explicit definitions from live prose (both "Expanded (ACR)" and "ACR (Expanded)")
        self.assertIn('SLA', acrs)
        self.assertIn('DURC', acrs)
        self.assertIn('IVA', acrs)
        self.assertIn('RMA', acrs)
        # Snapshot decoy inside Backup/ MUST NOT be extracted
        self.assertNotIn('BOT', acrs)

        # Strictly proposed, NEVER auto-confirmed during inspect!
        self.assertEqual(bridges.list_bridges(self.index), [])
        for p in g_props:
            self.assertEqual(p['trust'], 'untrusted_source_text')
            self.assertEqual(p['action']['type'], 'bridge_add')
            self.assertEqual(p['action']['status'], 'proposed')

        # Even approving a glossary_seed proposal inserts a `proposed` bridge (never auto-confirmed!)
        sla_pid = acrs['SLA']['id']
        res = _run_cli(['calibrate', 'approve', str(sla_pid), '--author', 'Owner', '--workspace', str(self.work)])
        self.assertEqual(res['approved'][0]['outcome']['status'], 'proposed')
        bid = res['approved'][0]['outcome']['bridge_id']
        self.assertEqual(bridges.list_bridges(self.index, bid)[0]['status'], 'proposed')

    # --- S4.3: atlas eval / collauda & calibrate approve --save-eval ---

    def test_s43_eval_runner_revision_stability_and_save_eval(self):
        # Link materials.md -> exceptions.md explicitly so `expected_related_paths` is deterministic
        with connect(self.index) as db:
            mat_ref = reference(db, db.execute(
                "SELECT n.id FROM nodes n JOIN sources s ON s.id=n.sid "
                "WHERE n.kind='passage' AND s.path='public/materials.md' AND n.sample LIKE '%gypsum%' LIMIT 1"
            ).fetchone()['id'])
            exc_ref = reference(db, db.execute(
                "SELECT n.id FROM nodes n JOIN sources s ON s.id=n.sid "
                "WHERE n.kind='passage' AND s.path='public/exceptions.md' AND n.sample LIKE '%hydroboard%' LIMIT 1"
            ).fetchone()['id'])
        memory.add_note(
            self.index, 'Use hydroboard in wet areas.', 'Wet room exception',
            [mat_ref], [exc_ref], author='Owner', status='confirmed', kind='eccezione_deroga',
        )

        # Build WORKSPACE/evals.jsonl exercising every selector
        eval_file = self.work / 'evals.jsonl'
        cases = [
            {
                'id': 'materials-and-related',
                'query': 'plasterboard panels dispatch',
                'role': 'customer',
                'expected_paths': ['public/materials.md'],
                'expected_sections': ['public/materials.md#Plasterboard Panels'],
                'expected_related_paths': ['public/exceptions.md'],
                'forbidden_paths': ['internal/**'],
                'must_contain_terms': ['gypsum', 'DURC'],
            },
            {
                'id': 'tabular-products',
                'query': 'Shower Trays BATHROOM',
                'role': 'customer',
                'expected_table': 'products',
                'forbidden_paths': ['internal/secret.md'],
            },
            {
                'id': 'role-isolation-canary',
                'query': 'INTERNAL_CANARY_S4 supervisor margin',
                'role': 'customer',
                'forbidden_paths': ['internal/secret.md', 'internal/**'],
            },
        ]
        eval_file.write_text('\n'.join(json.dumps(c) for c in cases) + '\n', encoding='utf-8')

        # 1. All pass -> exit code 0
        code, out_s, err_s = _run_main(['eval', '--workspace', str(self.work), '--json'])
        self.assertEqual(code, 0, err_s)
        rep = json.loads(out_s)
        self.assertTrue(rep['passed'])
        self.assertEqual(rep['passed_count'], 3)
        self.assertEqual(rep['failed_count'], 0)

        # 2. Revision stability: edit `public/materials.md` prepending new sections so ALL numeric node IDs change on update!
        with connect(self.index) as db:
            old_ids = [r[0] for r in db.execute(
                "SELECT n.id FROM nodes n JOIN sources s ON s.id=n.sid WHERE s.path='public/materials.md' ORDER BY n.id"
            ).fetchall()]
        mat_p = self.src / 'public' / 'materials.md'
        mat_p.write_text(
            '# Building Materials\n\n'
            '## Revision Preamble\n\n'
            'Added new editorial section before existing content so node IDs shift completely.\n\n'
            + mat_p.read_text(encoding='utf-8').split('# Building Materials\n\n', 1)[1],
            encoding='utf-8',
        )
        cli.update(self.src, self.index)
        with connect(self.index) as db:
            new_ids = [r[0] for r in db.execute(
                "SELECT n.id FROM nodes n JOIN sources s ON s.id=n.sid WHERE s.path='public/materials.md' ORDER BY n.id"
            ).fetchall()]
        self.assertNotEqual(old_ids, new_ids)

        # Re-run `atlas eval` (using Italian alias `collauda`) -> STILL passes 100%!
        code_after, out_after, _ = _run_main(['collauda', '--workspace', str(self.work), '--json'])
        self.assertEqual(code_after, 0)
        self.assertTrue(json.loads(out_after)['passed'])

        # 3. Failing eval (`forbidden_paths` leak under admin + missing expected path) -> exit code != 0 + `--fail-fast`
        bad_file = self.root / 'bad_evals.jsonl'
        bad_file.write_text(
            json.dumps({
                'id': 'forbidden-hit-as-admin',
                'query': 'INTERNAL_CANARY_S4 supervisor margin',
                'forbidden_paths': ['internal/secret.md'],
            }) + '\n' +
            json.dumps({
                'id': 'should-not-run-under-fail-fast',
                'query': 'plasterboard',
                'expected_paths': ['public/nonexistent.md'],
            }) + '\n',
            encoding='utf-8',
        )
        code_fail, out_fail, _ = _run_main([
            'eval', '--file', str(bad_file), '--fail-fast', '--workspace', str(self.work), '--json',
        ])
        self.assertEqual(code_fail, 1)
        fail_rep = json.loads(out_fail)
        self.assertFalse(fail_rep['passed'])
        self.assertEqual(fail_rep['executed'], 1)
        self.assertTrue(fail_rep['stopped_early'])
        self.assertIn('forbidden_paths', fail_rep['results'][0]['failures'][0])

        # `--role customer` runs the same `bad_file` under customer role -> first case passes (internal hidden), second fails
        code_ro, out_ro, _ = _run_main([
            'eval', '--file', str(bad_file), '--role', 'customer', '--workspace', str(self.work), '--json',
        ])
        self.assertEqual(code_ro, 1)
        ro_rep = json.loads(out_ro)
        self.assertEqual(ro_rep['results'][0]['status'], 'pass')
        self.assertEqual(ro_rep['results'][1]['status'], 'fail')

        # 4. `calibrate approve --save-eval` appends a passing regression case to WORKSPACE/evals.jsonl
        b_prop = bridges.add_bridge(
            self.index, 'sheetrock ceiling', 'section', 'public/materials.md#Plasterboard Panels',
            role_scope='customer', author='agent', status='proposed',
        )
        insp = _run_cli(['calibrate', 'inspect', '--workspace', str(self.work), '--json'])
        pid = next(p['id'] for p in insp['proposals'] if p['kind'] == 'bridge_confirm' and p['evidence']['bridge_id'] == b_prop['id'])
        app = _run_cli([
            'calibrate', 'approve', str(pid), '--author', 'Owner', '--save-eval',
            '--workspace', str(self.work), '--json',
        ])
        self.assertEqual(len(app['evals_saved']), 1)
        saved = app['evals_saved'][0]
        self.assertEqual(saved['query'], 'sheetrock ceiling')
        self.assertEqual(saved['role'], 'customer')
        self.assertEqual(saved['expected_sections'], ['public/materials.md#Plasterboard Panels'])

        # Run `atlas eval` again -> all 4 cases (original 3 + auto-saved 4th) pass!
        code_final, out_final, _ = _run_main(['eval', '--workspace', str(self.work), '--json'])
        self.assertEqual(code_final, 0)
        final_rep = json.loads(out_final)
        self.assertTrue(final_rep['passed'])
        self.assertEqual(final_rep['passed_count'], 4)


if __name__ == '__main__':
    unittest.main()
