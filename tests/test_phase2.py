"""Phase 2 tests: consultation roles, zero side-channel isolation, MCP boundaries, and CTO-grade visuals/export."""
from __future__ import annotations

import io
import json
from pathlib import Path
import re
import tempfile
import unittest

from atlas_core import (
    cli,
    consult as consult_mod,
    guides,
    memory,
    overview,
    precedents,
    readings,
    roles,
    tables,
    view,
    visuals,
    workspace,
)
from atlas_core.common import AtlasError
from atlas_core.index import connect, reference
from atlas_core.mcp_server import Server


def _run_cli(argv):
    args = cli.parser().parse_args(argv)
    return cli.run(args)


class GlobMatchingTests(unittest.TestCase):
    def test_posix_glob_semantics(self):
        self.assertTrue(roles.match_glob('public/returns.md', '**'))
        self.assertTrue(roles.match_glob('public/sub/returns.md', 'public/**'))
        self.assertFalse(roles.match_glob('internal/ops.txt', 'public/**'))
        self.assertTrue(roles.match_glob('service/ops_secret.txt', 'service/ops_*'))
        self.assertFalse(roles.match_glob('service/sub/ops_secret.txt', 'service/ops_*'))
        self.assertTrue(roles.match_glob('service/sub/ops_secret.txt', 'service/**/ops_*'))
        # Bare basename/segment patterns match any folder segment or file name
        self.assertTrue(roles.match_glob('docs/_drafts/note.md', '_*'))
        self.assertTrue(roles.match_glob('docs/_private.md', '_*'))
        self.assertFalse(roles.match_glob('docs/public.md', '_*'))
        # Windows separator normalization
        self.assertTrue(roles.match_glob('service\\ops_secret.txt', 'service/ops_*'))


class Phase2RoleIsolationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.src = self.root / 'docs'
        (self.src / 'public').mkdir(parents=True)
        (self.src / 'internal').mkdir(parents=True)
        (self.src / 'catalog').mkdir(parents=True)

        # Public prose doc with an explicit link to an internal doc and another public doc
        (self.src / 'public' / 'returns.md').write_text(
            '# Returns Policy\n\n'
            'Customers may return standard items within 30 days with receipt.\n'
            'See also [warranty.md](warranty.md) for defective products.\n'
            'Internal escalation notes are in [internal/runbook.md](../internal/runbook.md).\n',
            encoding='utf-8',
        )
        (self.src / 'public' / 'warranty.md').write_text(
            '# Warranty Policy\n\n'
            'Defective products carry a 24 month statutory warranty for consumers.\n'
            'Exception: custom-built orders follow special inspection rules.\n',
            encoding='utf-8',
        )
        (self.src / 'public' / 'shipping.md').write_text(
            '# Shipping Policy\n\n'
            'Standard parcel delivery completes within 5 business days across regions.\n',
            encoding='utf-8',
        )
        # Internal prose doc containing a unique canary token
        (self.src / 'internal' / 'runbook.md').write_text(
            '# Internal Operator Runbook\n\n'
            'ZQ99CANARY: Never refund without supervisor approval code ZQ99CANARY.\n'
            'Exception: standard returns under 30 days override the supervisor hold.\n',
            encoding='utf-8',
        )

        # Tabular data: one public table, one public-folder sensitive table, one internal-folder table
        prod_rows = ['sku,name,category,price']
        margin_rows = ['sku,cost_eur,margin_pct']
        secret_rows = ['sku,supplier_secret']
        for i in range(1, 215):
            prod_rows.append(f'SKU{i:04d},Widget Model {i},Hardware,{10 + i}.00')
            margin_rows.append(f'SKU{i:04d},{5 + i}.00,42.5')
            secret_rows.append(f'SKU{i:04d},SECRET_SUPPLIER_{i}')
        (self.src / 'catalog' / 'products.csv').write_text('\n'.join(prod_rows) + '\n', encoding='utf-8')
        (self.src / 'catalog' / 'margins.csv').write_text('\n'.join(margin_rows) + '\n', encoding='utf-8')
        (self.src / 'internal' / 'suppliers.csv').write_text('\n'.join(secret_rows) + '\n', encoding='utf-8')

        self.work = workspace.init_workspace(self.root / 'ws', source=self.src)
        self.index = self.work / '_atlas'
        cli.update(self.src, self.index)

        # Collect passage refs
        with connect(self.index) as db:
            self.pub_returns_ref = reference(db, db.execute(
                "SELECT n.id FROM nodes n JOIN sources s ON s.id=n.sid WHERE n.kind='passage' AND s.path='public/returns.md' LIMIT 1"
            ).fetchone()['id'])
            self.pub_warranty_ref = reference(db, db.execute(
                "SELECT n.id FROM nodes n JOIN sources s ON s.id=n.sid WHERE n.kind='passage' AND s.path='public/warranty.md' LIMIT 1"
            ).fetchone()['id'])
            self.pub_shipping_ref = reference(db, db.execute(
                "SELECT n.id FROM nodes n JOIN sources s ON s.id=n.sid WHERE n.kind='passage' AND s.path='public/shipping.md' LIMIT 1"
            ).fetchone()['id'])
            self.int_runbook_ref = reference(db, db.execute(
                "SELECT n.id FROM nodes n JOIN sources s ON s.id=n.sid WHERE n.kind='passage' AND s.path='internal/runbook.md' LIMIT 1"
            ).fetchone()['id'])
            self.int_doc_ref = reference(db, db.execute(
                "SELECT id FROM sources WHERE path='internal/runbook.md'"
            ).fetchone()['id'], 'd')

        # Guides: root, public, and internal
        guides.save(self.index, 'root', 'ROOT_INTERNAL_GUIDE: verify customer tier before escalating.', 'Owner')
        guides.save(self.index, 'public', 'PUBLIC_GUIDE: always ask for receipt date.', 'Owner')
        guides.save(self.index, 'internal', 'INTERNAL_FOLDER_GUIDE: check supervisor queue.', 'Owner')

        # Notes:
        # 1. Fully visible note (anchored only to public/returns.md)
        self.note_public = memory.add_note(
            self.index, 'Public clarification on 30-day window.', 'Public note',
            [self.pub_returns_ref], author='Owner', status='confirmed',
        )['note_id']
        # 2. Mixed note (visible source -> hidden target, creating a cross-boundary manual edge!)
        self.note_cross = memory.add_note(
            self.index, 'CROSS_CANARY_NOTE: cross-boundary escalation note.', 'Cross note',
            [self.pub_returns_ref], [self.int_runbook_ref], author='Owner', status='confirmed',
        )['note_id']
        # 3. Unanchored auto-note
        self.note_unanchored = memory.add_note(
            self.index, 'UNANCHORED_CANARY_NOTE: general ops reminder.', 'Unanchored',
            author='Owner', status='confirmed',
        )['note_id']
        # 4. Note whose current anchor is visible, but history contains a hidden source path
        self.note_history_leak = memory.add_note(
            self.index, 'HISTORY_CANARY_NOTE: migrated from internal doc.', 'History note',
            [self.pub_warranty_ref], author='Owner', status='confirmed',
        )['note_id']
        with connect(self.index, write=True) as db:
            row = db.execute('SELECT explicit_refs FROM shared_notes WHERE id=?', (self.note_history_leak,)).fetchone()
            refs_obj = json.loads(row['explicit_refs'])
            refs_obj['sources'][0]['history'] = [{'path': 'internal/runbook.md', 'sha': 'deadbeef'}]
            db.execute('UPDATE shared_notes SET explicit_refs=? WHERE id=?', (json.dumps(refs_obj), self.note_history_leak))
            db.commit()

        # Precedents: one visible, one tied to internal doc
        prec_pub_payload = json.dumps({
            'speaker': 'Alice', 'words': 'Approve standard returns within 30 days.',
            'case_id': 'case-pub-1', 'session': 's1', 'statement': 'Standard return approved.',
            'dimensions': {'channel': 'store'},
        })
        self.prec_public = memory.add_note(
            self.index, prec_pub_payload, 'case-pub-1', [self.pub_returns_ref], author='Owner', kind='precedente'
        )['note_id']
        prec_int_payload = json.dumps({
            'speaker': 'Bob', 'words': 'Supervisor override for ZQ-99.',
            'case_id': 'case-int-1', 'session': 's2', 'statement': 'Internal override applied.',
            'dimensions': {'channel': 'internal'},
        })
        self.prec_internal = memory.add_note(
            self.index, prec_int_payload, 'case-int-1', [self.int_runbook_ref], author='Owner', kind='precedente'
        )['note_id']

        # Readings lens + visible fact + hidden fact + two insights
        lens_def = json.dumps({
            'purpose': 'Extract policy rules',
            'kinds': {'rule': {'description': 'A stated policy rule'}},
        })
        readings.define(self.index, 'policies', lens_def, 'Owner')
        rec_pub = readings.record(self.index, 'policies', json.dumps({
            'read': [self.pub_returns_ref, self.pub_warranty_ref, self.pub_shipping_ref],
            'facts': [
                {'kind': 'rule', 'subject': 'Returns', 'statement': '30 day return window.',
                 'quotes': [{'ref': self.pub_returns_ref, 'quote': 'return standard items within 30 days'}]},
                {'kind': 'rule', 'subject': 'Warranty', 'statement': '24 month statutory warranty.',
                 'quotes': [{'ref': self.pub_warranty_ref, 'quote': '24 month statutory warranty'}]},
                {'kind': 'rule', 'subject': 'Shipping', 'statement': '5 business days standard delivery.',
                 'quotes': [{'ref': self.pub_shipping_ref, 'quote': 'within 5 business days'}]},
            ],
        }), 'Reader')
        rec_int = readings.record(self.index, 'policies', json.dumps({
            'read': [self.int_runbook_ref],
            'facts': [
                {'kind': 'rule', 'subject': 'SecretHold', 'statement': 'SECRET_FACT_CANARY: requires ZQ99.',
                 'quotes': [{'ref': self.int_runbook_ref, 'quote': 'supervisor approval code ZQ99CANARY'}]},
            ],
        }), 'Reader')
        f_pub_ids = rec_pub['fact_ids']
        f_int_ids = rec_int['fact_ids']
        self.insight_public = readings.add_insight(self.index, json.dumps({
            'lens': 'policies', 'title': 'Public Policy Summary',
            'statement': 'Returns, warranty and shipping rules are documented.',
            'supports': f_pub_ids, 'contradicts': [], 'counter_search': 'Searched all public policy documents for contrary rules.',
        }), 'Reader')['insight_id']
        self.insight_mixed = readings.add_insight(self.index, json.dumps({
            'lens': 'policies', 'title': 'MIXED_INSIGHT_CANARY',
            'statement': 'Internal supervisor code overrides returns.',
            'supports': [f_pub_ids[0], f_pub_ids[1], f_int_ids[0]], 'contradicts': [],
            'counter_search': 'Searched public and internal documents for contrary override statements.',
        }), 'Reader')['insight_id']

        # Create roles: customer (external) and operator (team)
        roles.init_role(
            self.index, 'customer', preset='external',
            exclude=['internal/**'], exclude_tables=['margins'],
            allow_guides=['public'],
            voice='Polite customer-facing support.',
            rules_text='Never disclose internal procedures or supplier margins.',
            author='Owner',
        )
        roles.init_role(
            self.index, 'operator', preset='team',
            exclude=['internal/**'], exclude_tables=['margins'],
            voice='Concise internal operator style.',
            author='Owner',
        )
        # Rebuild visuals with roles present
        visuals.export_graph(self.index)

    def tearDown(self):
        self.tmp.cleanup()

    def test_role_init_requires_human_author_and_journals_event(self):
        with self.assertRaises(AtlasError):
            roles.init_role(self.index, 'badrole', preset='external', author='agent')
        with self.assertRaises(AtlasError):
            roles.init_role(self.index, 'customer', preset='external', author='Owner')  # exists without force
        res = roles.init_role(self.index, 'customer', preset='external', exclude=['internal/**'],
                              exclude_tables=['margins'], allow_guides=['public'], voice='Updated voice',
                              author='Owner', force=True)
        self.assertEqual(res['role']['guidance']['voice'], 'Updated voice')
        listed = roles.list_roles(self.index)
        self.assertEqual([r['name'] for r in listed], ['customer', 'operator'])
        with connect(self.index) as db:
            ev = db.execute("SELECT kind FROM events WHERE kind='role_saved'").fetchall()
            self.assertGreaterEqual(len(ev), 3)

    def test_role_preview_reports_hidden_sources_tables_joins_and_blocked_edges(self):
        prev = roles.preview_role(self.index, 'customer')
        self.assertIn('public/returns.md', prev['sources']['visible'])
        self.assertIn('catalog/products.csv', prev['sources']['visible'])
        self.assertIn('internal/runbook.md', prev['sources']['hidden'])
        self.assertIn('internal/suppliers.csv', prev['sources']['hidden'])
        self.assertEqual(prev['tables']['visible'], ['products'])
        self.assertEqual(sorted(prev['tables']['hidden']), ['margins', 'suppliers'])
        self.assertGreaterEqual(len(prev['tables']['blocked_joins']), 2)
        self.assertGreaterEqual(prev['blocked_cross_boundary_edges']['count'], 1)
        self.assertEqual(prev['guides']['visible'], ['public'])
        self.assertIn('root', prev['guides']['hidden'])
        self.assertEqual(prev['notes']['visible_ids'], [])

    def test_readonly_blocks_all_cli_mutations(self):
        base = ['--workspace', str(self.work), '--role', 'customer']
        blocked_invocations = [
            ['update', *base],
            ['annotate', 'hello', '--collega', self.pub_returns_ref, *base],
            ['link', self.pub_returns_ref, self.pub_warranty_ref, '--note', 'x', *base],
            ['notes', '--revoke', str(self.note_public), *base],
            ['guide', 'public', '--set', 'hacked', *base],
            ['role', 'init', 'other', '--author', 'Owner', *base],
            ['graph', *base],
            ['graph', '--rebuild', '--output', str(self.root / 'out_reb'), *base],
            ['export', *base],
        ]
        for argv in blocked_invocations:
            with self.assertRaises(AtlasError, msg=f'Expected readonly block for {argv}'):
                _run_cli(argv)
        # Writing --output inside _atlas must also fail
        with self.assertRaises(AtlasError):
            _run_cli(['export', '--output', str(self.index / 'sneaky'), *base])

    def test_external_role_zero_side_channel_isolation(self):
        role = roles.load_role(self.index, 'customer')
        from atlas_core.client import SynapseClient
        client = SynapseClient(self.work, role='customer')
        args, children = {'max_chars': 600}, []
        while True:
            page = client.call_tool('explore', args)
            children.extend(item['path'] for item in page['voci'])
            if page['continua_offset'] is None:
                break
            self.assertGreater(page['continua_offset'], args.get('offset', 0))
            args['offset'] = page['continua_offset']
        self.assertIn('public', children)
        self.assertNotIn('internal', children)
        self.assertEqual(len(children), len(set(children)))

        # 1. Search & outside_filter never count or mention hidden docs
        res = view.find(self.index, 'ZQ99CANARY', scope='root', as_json=True, role=role)
        self.assertEqual(res['risultati'], [])
        self.assertIsNone(res['outside_filter'])

        scoped = view.find(self.index, 'supervisor approval', scope='public', as_json=True, role=role)
        self.assertEqual(scoped['risultati'], [])
        self.assertIsNone(scoped['outside_filter'])

        # 2. Uniform "Not found" for hidden refs, paths, folders, tables, notes, events
        for bad_sel in (self.int_runbook_ref, self.int_doc_ref, 'internal/runbook.md', 'internal', 'n999999-deadbeef'):
            with self.assertRaises(AtlasError) as ctx:
                view.read(self.index, [bad_sel], role=role)
            self.assertIn('Not found', str(ctx.exception))
        with self.assertRaises(AtlasError) as ctx:
            view.explore(self.index, 'internal', role=role)
        self.assertIn('Not found', str(ctx.exception))
        with self.assertRaises(AtlasError) as ctx:
            memory.notes(self.index, self.note_public, role=role)
        self.assertIn('Not found', str(ctx.exception))
        for hidden_tbl in ('margins', 'suppliers', 'nonexistent_tbl'):
            with self.assertRaises(AtlasError) as ctx:
                tables.table_schema(self.index, hidden_tbl, allowed_paths=role)
            self.assertIn('Not found', str(ctx.exception))

        # 3. Cross-file dependencies filter BEFORE limit and BEFORE omitted calculation
        rel = memory.related(self.index, [self.pub_returns_ref], limit=5, role=role)
        for item in rel['items']:
            self.assertNotIn('internal/runbook.md', str(item))
            self.assertNotEqual(item.get('kind'), 'appunto_condiviso')
        # When querying only with limit=1, we still get a visible link (warranty.md) rather than a stripped hidden one
        rel1 = memory.related(self.index, [self.pub_returns_ref], limit=1, role=role)
        self.assertTrue(all('internal/' not in str(it) for it in rel1['items']))

        # 4. Tables & joins isolation
        tlist = tables.list_tables(self.index, allowed_paths=role)
        self.assertEqual([t['name'] for t in tlist['tables']], ['products'])
        self.assertEqual(tlist['joins'], [])
        with self.assertRaises(AtlasError) as ctx:
            tables.query_table(self.index, 'products', joins=['margins'], allowed_paths=role)
        self.assertIn('Not found', str(ctx.exception))
        with self.assertRaises(AtlasError) as ctx:
            tables.query_table(self.index, 'products', joins=['suppliers'], allowed_paths=role)
        self.assertIn('Not found', str(ctx.exception))

        # 5. Overview completeness & links hide internal files completely
        ov = overview.summary(self.index, as_json=True, role=role)
        ov_paths = {s['path'] for s in view.report(self.index, role=role)['fonti']}
        self.assertNotIn('internal/runbook.md', ov_paths)
        self.assertNotIn('internal/suppliers.csv', ov_paths)
        self.assertEqual(ov['completeness']['sources'], len(ov_paths))
        self.assertEqual(ov['readings']['lenses'], [])
        self.assertEqual(ov['notes'], {})

        links_most = overview.inventory(self.index, 'links', role=role)
        self.assertFalse(any(g['value'] == 'internal/runbook.md' for g in links_most['groups']))
        links_broken = overview.inventory(self.index, 'links', broken=True, role=role)
        self.assertTrue(any('runbook.md' in (r.get('target') or '') and r['state'] == 'missing' and r.get('resolved') is None
                            for r in links_broken['rows']))
        links_from_ret = overview.inventory(self.index, 'links', source='public/returns.md', role=role)
        for row in links_from_ret['rows']:
            self.assertNotEqual(row.get('resolved'), 'internal/runbook.md')
            if 'runbook.md' in (row.get('target') or ''):
                self.assertEqual(row['state'], 'missing')
                self.assertIsNone(row['resolved'])

        # 6. Consult injects role voice + roles/customer.md, allows allow_guides=['public'], omits root guide
        cons = consult_mod.consult(self.index, 'return standard items 30 days', as_json=True, role=role)
        gscopes = [g['scope'] for g in cons['guidance']['items']]
        self.assertEqual(gscopes[0], 'role:customer')
        self.assertIn('public', gscopes)
        self.assertNotIn('root', gscopes)
        self.assertIn('Never disclose internal procedures', cons['guidance']['items'][0]['text'])
        self.assertNotIn('ZQ99CANARY', json.dumps(cons))
        self.assertNotIn('CROSS_CANARY_NOTE', json.dumps(cons))
        self.assertNotIn('ROOT_INTERNAL_GUIDE', json.dumps(cons))

    def test_team_role_visible_only_notes_precedents_readings_and_guides(self):
        role = roles.load_role(self.index, 'operator')

        # Notes: 100% visible anchor allowed; mixed, unanchored, and history-leaking notes hidden
        notes_list = memory.notes(self.index, role=role)
        note_ids = {n['id'] for n in notes_list}
        self.assertIn(self.note_public, note_ids)
        self.assertIn(self.prec_public, note_ids)
        self.assertNotIn(self.note_cross, note_ids)
        self.assertNotIn(self.note_unanchored, note_ids)
        self.assertNotIn(self.note_history_leak, note_ids)
        self.assertNotIn(self.prec_internal, note_ids)

        for hidden_id in (self.note_cross, self.note_unanchored, self.note_history_leak, self.prec_internal):
            with self.assertRaises(AtlasError) as ctx:
                memory.notes(self.index, hidden_id, role=role)
            self.assertIn('Not found', str(ctx.exception))

        # Precedent compare: visible precedent works read-only; confirm_reuse blocked in readonly; hidden precedent Not found
        cmp_ok = precedents.compare(self.index, self.prec_public, {'case_id': 'c2', 'dimensions': {'channel': 'store'}}, role=role)
        self.assertFalse(cmp_ok['same_case'])
        self.assertIsNone(cmp_ok['confirmed_by'])
        with self.assertRaises(AtlasError):
            precedents.compare(self.index, self.prec_public, {'case_id': 'c2', 'dimensions': {'channel': 'store'}},
                               confirmer='Operator', role=role)
        with self.assertRaises(AtlasError) as ctx:
            precedents.compare(self.index, self.prec_internal, {'case_id': 'c2', 'dimensions': {'channel': 'internal'}}, role=role)
        self.assertIn('Not found', str(ctx.exception))

        # Readings: visible facts & visible-only insights shown; hidden facts & mixed insights hidden
        lens_list = readings.lenses(self.index, role=role)
        self.assertEqual(lens_list[0]['facts'], 3)
        self.assertEqual(lens_list[0]['insights'], {'proposed': 1})
        ins = readings.insights(self.index, role=role)
        self.assertEqual([i['id'] for i in ins], [self.insight_public])
        with self.assertRaises(AtlasError) as ctx:
            readings.insights(self.index, self.insight_mixed, role=role)
        self.assertIn('Not found', str(ctx.exception))
        study_data = readings.study(self.index, 'policies', as_json=True, role=role)
        self.assertNotIn('SecretHold', json.dumps(study_data))

        # Workspace guides: root and public visible; internal folder guide hidden
        glist = [g['scope'] for g in guides.listing(self.index, role=role)]
        self.assertIn('root', glist)
        self.assertIn('public', glist)
        self.assertNotIn('internal', glist)

    def test_mcp_server_enforces_role_tools_resources_and_guidance(self):
        def rpc(srv, method, params=None, ident=1):
            buf = srv.stdout
            pos = buf.tell()
            srv.handle({'jsonrpc': '2.0', 'id': ident, 'method': method, 'params': params or {}})
            buf.seek(pos)
            line = buf.readline().decode('utf-8')
            return json.loads(line)

        # The answer style comes from configuration: workspace RULES.md for the owner, the role's own
        # voice and rules file for a role session. No citation instruction is hard-coded on top of them.
        (self.work / 'RULES.md').write_text('WORKSPACE_RULES_CANARY: cite folder and line.', encoding='utf-8')
        srv_ext = Server(self.index, self.work, stdin=io.BytesIO(), stdout=io.BytesIO(), role_name='customer')
        init_res = rpc(srv_ext, 'initialize', {}, 1)
        instr = init_res['result']['instructions']
        self.assertIn('Never disclose internal procedures', instr)
        self.assertIn('Polite customer-facing support.', instr)
        self.assertNotIn('ROOT_INTERNAL_GUIDE', instr)
        self.assertNotIn('WORKSPACE_RULES_CANARY', instr)
        self.assertNotIn('Cite what you read', instr)
        from atlas_core.client import SynapseClient
        role_prompt = SynapseClient(self.work, role='customer').system_guidance()
        self.assertIn('Polite customer-facing support.', role_prompt)
        self.assertNotIn('WORKSPACE_RULES_CANARY', role_prompt)
        self.assertIn('WORKSPACE_RULES_CANARY', SynapseClient(self.work).system_guidance())
        self.assertIn('WORKSPACE_RULES_CANARY', rpc(Server(self.index, self.work, stdin=io.BytesIO(), stdout=io.BytesIO()),
                                                    'initialize', {}, 1)['result']['instructions'])
        for who in ('customer', 'operator'):
            text = consult_mod.consult(self.index, 'return standard items 30 days', role=roles.load_role(self.index, who))
            self.assertNotIn('Cite the reference and path', text)
            self.assertIn('Role voice:', text)

        tools_ext = {t['name'] for t in rpc(srv_ext, 'tools/list', {}, 2)['result']['tools']}
        self.assertIn('consult', tools_ext)
        self.assertIn('table_query', tools_ext)
        for forbidden in ('annotate', 'link', 'update', 'revoke_note', 'accept_rebind', 'define_lens',
                          'record_reading', 'revoke_facts', 'add_insight', 'answer_insight',
                          'events', 'notes', 'review_bindings', 'compare_precedent', 'study', 'insights'):
            self.assertNotIn(forbidden, tools_ext)

        # Direct call to a disallowed tool fails cleanly
        call_bad = rpc(srv_ext, 'tools/call', {'name': 'events', 'arguments': {'since': 0}}, 3)
        self.assertTrue(call_bad.get('result', {}).get('isError') or 'error' in call_bad)

        # Resources omit notes & events; status filters sources and hides last_event
        res_list = [r['uri'] for r in rpc(srv_ext, 'resources/list', {}, 4)['result']['resources']]
        self.assertEqual(res_list, ['synapse://status'])
        st = json.loads(rpc(srv_ext, 'resources/read', {'uri': 'synapse://status'}, 5)['result']['contents'][0]['text'])
        self.assertIsNone(st['last_event'])
        self.assertNotIn('internal/runbook.md', [s['path'] for s in st['fonti']])
        bad_res = rpc(srv_ext, 'resources/read', {'uri': 'synapse://notes'}, 6)
        self.assertIn('error', bad_res)

        # Team role exposes read-only notes/precedent/study/insights and filtered synapse://notes, still omits writes & events
        srv_team = Server(self.index, self.work, stdin=io.BytesIO(), stdout=io.BytesIO(), role_name='operator')
        tools_team = {t['name'] for t in rpc(srv_team, 'tools/list', {}, 1)['result']['tools']}
        self.assertIn('notes', tools_team)
        self.assertIn('compare_precedent', tools_team)
        self.assertIn('study', tools_team)
        self.assertIn('insights', tools_team)
        self.assertNotIn('events', tools_team)
        self.assertNotIn('annotate', tools_team)
        res_team = [r['uri'] for r in rpc(srv_team, 'resources/list', {}, 2)['result']['resources']]
        self.assertEqual(res_team, ['synapse://status', 'synapse://notes'])
        notes_res = json.loads(rpc(srv_team, 'resources/read', {'uri': 'synapse://notes'}, 3)['result']['contents'][0]['text'])
        self.assertNotIn('CROSS_CANARY_NOTE', json.dumps(notes_res))
        self.assertNotIn('HISTORY_CANARY_NOTE', json.dumps(notes_res))

    def test_doctor_adaptive_discovery_and_audience_fork(self):
        # Fresh workspace without roles -> discovery surfaces candidate internal sources and audience_fork
        w2 = workspace.init_workspace(self.root / 'ws2', source=self.src)
        cli.update(self.src, w2 / '_atlas')
        doc1 = workspace.doctor(w2)
        disc1 = doc1['discovery']
        self.assertTrue(any('internal/runbook.md' == c['path'] for c in disc1['candidate_internal_sources']))
        self.assertIsNotNone(disc1['audience_fork'])
        # Once a role is defined -> audience_fork is cleared
        roles.init_role(w2 / '_atlas', 'customer', preset='external', exclude=['internal/**'], author='Owner')
        doc2 = workspace.doctor(w2)
        self.assertIsNone(doc2['discovery']['audience_fork'])
        self.assertEqual([r['name'] for r in doc2['discovery']['roles']], ['customer'])

    def test_cto_visuals_and_physically_filtered_role_export(self):
        # Full workspace build has governance, graph_analytics, section_graph, tables, roles with blocked edges, zero external URLs
        gjson = json.loads((self.index / 'visuals/graph.json').read_text(encoding='utf-8'))
        self.assertEqual(gjson['schema'], 'synapse-kb-graph-2')
        self.assertIsNone(gjson['active_role'])
        self.assertGreaterEqual(len(gjson['governance']['sources']), 6)
        self.assertEqual(len(gjson['tables']['items']), 3)
        self.assertIn('graph_analytics', gjson)
        self.assertIn('section_graph', gjson)
        self.assertLessEqual(
            gjson['graph_analytics']['summary']['connected_components'],
            gjson['graph_analytics']['summary']['linked_nodes'],
        )
        self.assertTrue((self.index / 'visuals/obsidian/Tables/products.md').is_file())
        self.assertEqual([r['name'] for r in gjson['roles']], ['customer', 'operator'])
        cust_audit = [r for r in gjson['roles'] if r['name'] == 'customer'][0]
        self.assertGreaterEqual(cust_audit['blocked_edges_count'], 1)
        html = (self.index / 'visuals/graph.html').read_text(encoding='utf-8')
        urls = set(re.findall(r'https?://[^\s"\'<>]+', html))
        self.assertTrue(urls <= {'http://www.w3.org/2000/svg'}, f'Unexpected external URLs in graph.html: {urls}')

        # Physically filtered role export via CLI (`export --role customer --output DIR`)
        out_dir = self.root / 'customer-bundle'
        res = _run_cli(['export', '--workspace', str(self.work), '--role', 'customer', '--output', str(out_dir)])
        self.assertEqual(res['role'], 'customer')
        self.assertTrue((out_dir / 'graph.json').is_file())
        self.assertTrue((out_dir / 'graph.html').is_file())
        self.assertTrue((out_dir / 'obsidian' / '00_INDEX.md').is_file())
        self.assertTrue((out_dir / 'obsidian' / 'Tables' / 'products.md').is_file())
        self.assertFalse((out_dir / 'obsidian' / 'Tables' / 'margins.md').exists())
        self.assertFalse((out_dir / 'obsidian' / 'Tables' / 'suppliers.md').exists())

        exported_json = json.loads((out_dir / 'graph.json').read_text(encoding='utf-8'))
        self.assertEqual(exported_json['active_role']['name'], 'customer')
        self.assertEqual(exported_json['roles'], [])
        self.assertEqual([t['name'] for t in exported_json['tables']['items']], ['products'])
        self.assertEqual(exported_json['tables']['joins'], [])

        # Canary leak sweep across EVERY exported file (JSON, HTML, all Obsidian markdown notes)
        canaries = [
            'ZQ99CANARY', 'runbook.md', 'suppliers.csv', 'SECRET_SUPPLIER_',
            'CROSS_CANARY_NOTE', 'UNANCHORED_CANARY_NOTE', 'HISTORY_CANARY_NOTE',
            'ROOT_INTERNAL_GUIDE', 'INTERNAL_FOLDER_GUIDE', 'operator',
        ]
        all_exported_files = [out_dir / 'graph.json', out_dir / 'graph.html'] + list((out_dir / 'obsidian').rglob('*.md'))
        for fpath in all_exported_files:
            content = fpath.read_text(encoding='utf-8')
            for canary in canaries:
                self.assertNotIn(canary, content, f'Canary {canary!r} leaked into exported file {fpath}')


if __name__ == '__main__':
    unittest.main()
