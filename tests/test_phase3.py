"""Phase 3 tests: lexical/semantic bridges, redacted telemetry, hardened review queue, calibrate workflow, and MCP."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import io
import json
from pathlib import Path
import tempfile
import unittest

from unittest import mock

from atlas_core import (
    bridges,
    calibrate,
    cli,
    client as client_mod,
    consult as consult_mod,
    events,
    guides,
    memory,
    roles,
    tables,
    telemetry,
    view,
    workspace,
)
from atlas_core.common import AtlasError
from atlas_core.index import build, connect, reference
from atlas_core.mcp_server import Server


def _run_cli(argv):
    args = cli.parser().parse_args(argv)
    return cli.run(args)


def _rpc(srv, method, params=None, ident=1):
    buf = srv.stdout
    pos = buf.tell()
    srv.handle({'jsonrpc': '2.0', 'id': ident, 'method': method, 'params': params or {}})
    buf.seek(pos)
    return json.loads(buf.readline().decode('utf-8'))


class TelemetryRedactionTests(unittest.TestCase):
    def test_deterministic_pii_redaction_preserves_domain_numbers_and_dates(self):
        raw = (
            'Cliente mario.rossi@example.com CF RSSMRA85M01H501Z '
            'IBAN IT60X0542811101000000123456 tel +39 333 123 4567 '
            'ordine 9876543210 P.IVA IT01234567890 SSN 123-45-6789 '
            'piatto doccia 70x120 data 2025-03-14 entro 30 giorni'
        )
        red = telemetry.redact_text(raw)
        self.assertIn('[EMAIL]', red)
        self.assertIn('[TAX_ID]', red)
        self.assertIn('[IBAN]', red)
        self.assertIn('[PHONE]', red)
        self.assertIn('[NUM_ID]', red)
        for secret in ('mario.rossi@example.com', 'RSSMRA85M01H501Z', 'IT60X0542811101000000123456',
                       '333 123 4567', '9876543210', 'IT01234567890', '123-45-6789'):
            self.assertNotIn(secret, red)
        # Non-PII dimensions, dates, and small policy numbers stay intact
        self.assertIn('70x120', red)
        self.assertIn('2025-03-14', red)
        self.assertIn('30 giorni', red)


class Phase3EndToEndTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.src = self.root / 'docs'
        (self.src / 'public').mkdir(parents=True)
        (self.src / 'internal').mkdir(parents=True)
        (self.src / 'catalog').mkdir(parents=True)

        (self.src / 'public' / 'materials.md').write_text(
            '# Building Materials\n\n'
            '## Plasterboard Panels\n\n'
            'Standard gypsum plasterboard panels are supplied in 120x200 cm sheets for dry partition walls.\n\n'
            '## Installation Rules\n\n'
            'Store dry partition boards flat indoors before mounting.\n',
            encoding='utf-8',
        )
        (self.src / 'public' / 'returns.md').write_text(
            '# Returns Guide\n\n'
            '## Standard Returns\n\n'
            'Standard products can be returned within 30 days with original receipt.\n\n'
            '## Defective Items\n\n'
            'Faulty goods are replaced or refunded under statutory warranty.\n',
            encoding='utf-8',
        )
        (self.src / 'internal' / 'escalation.md').write_text(
            '# Internal Escalation\n\n'
            '## Secret Override\n\n'
            'ZQ88SECRET: internal supervisor refund override code ZQ88SECRET.\n',
            encoding='utf-8',
        )

        # Tabular catalog (220 rows -> streaming tables.sqlite)
        prod_lines = ['sku,name,category,department,price']
        for i in range(1, 221):
            dept = 'BATHROOM' if i <= 80 else ('DRYWALL' if i <= 160 else 'HARDWARE')
            cat = 'Shower Enclosures' if i <= 40 else ('Shower Trays' if i <= 80 else ('Gypsum Boards' if i <= 160 else 'Fasteners'))
            prod_lines.append(f'SKU{i:05d},Item {cat} Model {i},{cat},{dept},{25 + i}.00')
        (self.src / 'catalog' / 'products.csv').write_text('\n'.join(prod_lines) + '\n', encoding='utf-8')

        secret_lines = ['sku,margin_code']
        for i in range(1, 221):
            secret_lines.append(f'SKU{i:05d},MARGIN_SECRET_{i}')
        (self.src / 'internal' / 'margins.csv').write_text('\n'.join(secret_lines) + '\n', encoding='utf-8')

        self.work = workspace.init_workspace(self.root / 'ws', source=self.src)
        self.index = self.work / '_atlas'
        cli.update(self.src, self.index)

        roles.init_role(
            self.index, 'customer', preset='external',
            exclude=['internal/**'],
            voice='Polite customer support.',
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

    def _enable_telemetry(self, extra_toml: str = ''):
        p = self.work / 'atlas.toml'
        txt = p.read_text(encoding='utf-8')
        p.write_text(txt + '\n[telemetry]\nenabled = true\n' + extra_toml + '\n', encoding='utf-8')

    # --- 1. Bridges: schema, backup, author guard, monotone revocation, matching, visibility, update tracking ---

    def test_bridges_lifecycle_matching_visibility_and_exact_non_starvation(self):
        # Confirming as `agent` is refused; proposing as `agent` succeeds
        with self.assertRaises(AtlasError):
            bridges.add_bridge(self.index, 'sheetrock|drywall', 'terms', 'plasterboard', status='confirmed', author='agent')
        b_prop = bridges.add_bridge(self.index, 'sheetrock|drywall', 'terms', 'plasterboard', author='agent')
        self.assertEqual(b_prop['status'], 'proposed')
        # Proposed bridge does NOT fire yet
        res_before = view.find(self.index, 'sheetrock', as_json=True)
        self.assertEqual(res_before['risultati'], [])

        # Confirming as `agent` is refused; human confirms
        with self.assertRaises(AtlasError):
            bridges.confirm_bridge(self.index, b_prop['id'], author='agent')
        b_conf = bridges.confirm_bridge(self.index, b_prop['id'], author='Owner')
        self.assertEqual(b_conf['status'], 'confirmed')

        # Backup file `_atlas/bridges.json` exists with content-addressed uid
        backup_data = json.loads((self.index / 'bridges.json').read_text(encoding='utf-8'))
        self.assertEqual(backup_data['schema'], 'synapse-kb-bridges-1')
        self.assertEqual(len(backup_data['bridges']), 1)
        self.assertEqual(backup_data['bridges'][0]['uid'], b_conf['uid'])

        # Whole-expression matching: "drywall" matches "drywall partition" but NOT "mydrywalling"
        self.assertEqual(len(bridges.match_query(self.index, 'how to mount drywall partition')), 1)
        self.assertEqual(bridges.match_query(self.index, 'mydrywalling'), [])

        # Search + consult return target passage labelled `via: bridge #<id>`
        res_after = view.find(self.index, 'sheetrock', as_json=True)
        self.assertGreaterEqual(len(res_after['risultati']), 1)
        self.assertEqual(res_after['risultati'][0]['fonte'], 'public/materials.md')
        self.assertEqual(res_after['risultati'][0]['via'], f'bridge #{b_conf["id"]}')
        cons = consult_mod.consult(self.index, 'sheetrock', as_json=True)
        self.assertEqual(cons['passages'][0]['via'], f'bridge #{b_conf["id"]}')
        cons_txt = consult_mod.consult(self.index, 'sheetrock', as_json=False)
        self.assertIn(f'via: bridge #{b_conf["id"]}', cons_txt)

        # Path, section, and table_filter bridges
        b_path = bridges.add_bridge(
            self.index, 'money back', 'path', 'public/returns.md', status='confirmed', author='Owner',
        )
        b_sec = bridges.add_bridge(
            self.index, 'broken appliance', 'section', 'public/returns.md#Defective Items',
            status='confirmed', author='Owner',
        )
        b_tab = bridges.add_bridge(
            self.index, 'two sided cabin|corner enclosure', 'table_filter', 'products:category=Shower Enclosures',
            status='confirmed', author='Owner',
        )

        # Section bridge resolves exact section passage
        res_sec = view.find(self.index, 'broken appliance', as_json=True)
        self.assertEqual(res_sec['risultati'][0]['fonte'], 'public/returns.md')
        self.assertEqual(res_sec['risultati'][0]['via'], f'bridge #{b_sec["id"]}')

        # Table filter bridge works in BOTH `table query` and federated `consult` probe
        tq = tables.query_table(self.index, 'products', text='two sided cabin', limit=5)
        self.assertEqual(tq['returned'], 5)
        self.assertTrue(all(r['category'] == 'Shower Enclosures' for r in tq['rows']))
        self.assertTrue(all(r['_via'] == f'bridge #{b_tab["id"]}' for r in tq['rows']))
        cons_tab = consult_mod.consult(self.index, 'corner enclosure', as_json=True)
        self.assertTrue(any(h.get('via') == f'bridge #{b_tab["id"]}' for h in cons_tab['tabular_matches']))

        # Exact conjunctive matches are NEVER starved by a bridge!
        # Query "Standard Returns money back" -> "Standard Returns" hits returns.md directly,
        # let's add a bridge on "plasterboard" pointing to returns.md and check that direct
        # conjunctive hits on materials.md stay strictly FIRST!
        b_nonstarve = bridges.add_bridge(
            self.index, 'plasterboard', 'path', 'public/returns.md', status='confirmed', author='Owner',
        )
        exact_res = view.find(self.index, 'plasterboard', limit=2, as_json=True)
        self.assertEqual(exact_res['risultati'][0]['fonte'], 'public/materials.md')
        self.assertNotIn('via', exact_res['risultati'][0])
        self.assertEqual(exact_res['risultati'][1]['via'], f'bridge #{b_nonstarve["id"]}')

        # Role visibility: bridges targeting hidden internal path/section/table NEVER fire for `customer`!
        bridges.add_bridge(self.index, 'override secret', 'path', 'internal/escalation.md', role_scope='*', status='confirmed', author='Owner')
        bridges.add_bridge(self.index, 'override secret', 'section', 'internal/escalation.md#Secret Override', role_scope='*', status='confirmed', author='Owner')
        bridges.add_bridge(self.index, 'margin lookup', 'table_filter', 'margins:margin_code=MARGIN_SECRET_1', role_scope='*', status='confirmed', author='Owner')
        cust_role = roles.load_role(self.index, 'customer')
        self.assertEqual(bridges.match_query(self.index, 'override secret', role=cust_role), [])
        self.assertEqual(bridges.match_query(self.index, 'margin lookup', role=cust_role), [])
        cust_cons = consult_mod.consult(self.index, 'override secret', as_json=True, role=cust_role)
        self.assertEqual(cust_cons['passages'], [])
        self.assertNotIn('ZQ88SECRET', json.dumps(cust_cons))

        # Role-specific bridge applies ONLY to that role
        b_cust_only = bridges.add_bridge(
            self.index, 'shop refund', 'path', 'public/returns.md', role_scope='customer', status='confirmed', author='Owner',
        )
        op_role = roles.load_role(self.index, 'operator')
        self.assertEqual([b['id'] for b in bridges.match_query(self.index, 'shop refund', role=cust_role)], [b_cust_only['id']])
        self.assertEqual(bridges.match_query(self.index, 'shop refund', role=op_role), [])
        self.assertEqual(bridges.match_query(self.index, 'shop refund', role=None), [])

        # Monotone revocation: revoked cannot be re-confirmed, re-added, or undone by import
        bridges.revoke_bridge(self.index, b_path['id'], author='Owner')
        self.assertEqual(bridges.match_query(self.index, 'money back'), [])
        with self.assertRaises(AtlasError):
            bridges.confirm_bridge(self.index, b_path['id'], author='Owner')
        with self.assertRaises(AtlasError):
            bridges.add_bridge(self.index, 'money back', 'path', 'public/returns.md', status='confirmed', author='Owner')
        fake_import = self.root / 'reimport.json'
        fake_import.write_text(json.dumps({
            'schema': 'synapse-kb-bridges-1',
            'bridges': [b_path | {'status': 'confirmed'}],
        }), encoding='utf-8')
        bridges.import_bridges(self.index, fake_import, author='Owner', keep_status=True)
        self.assertEqual(bridges.list_bridges(self.index, b_path['id'])[0]['status'], 'revoked')

    def test_structural_change_tracking_on_update(self):
        b_terms = bridges.add_bridge(self.index, 'syn1', 'terms', 'plasterboard', status='confirmed', author='Owner')
        b_path = bridges.add_bridge(self.index, 'syn2', 'path', 'public/materials.md', status='confirmed', author='Owner')
        b_sec = bridges.add_bridge(self.index, 'syn3', 'section', 'public/returns.md#Defective Items', status='confirmed', author='Owner')
        b_tab = bridges.add_bridge(self.index, 'syn4', 'table_filter', 'products:category=Shower Enclosures', status='confirmed', author='Owner')

        # 1. Routine typo edit in prose + daily price update in CSV -> ALL 4 bridges MUST stay `confirmed`!
        ret_p = self.src / 'public' / 'returns.md'
        ret_p.write_text(ret_p.read_text(encoding='utf-8').replace('statutory warranty', '24-month statutory warranty'), encoding='utf-8')
        csv_p = self.src / 'catalog' / 'products.csv'
        csv_p.write_text(csv_p.read_text(encoding='utf-8').replace('.00', '.50'), encoding='utf-8')
        upd1 = cli.update(self.src, self.index)
        self.assertEqual(upd1['bridges']['marked_review'], [])
        for bid in (b_terms['id'], b_path['id'], b_sec['id'], b_tab['id']):
            self.assertEqual(bridges.list_bridges(self.index, bid)[0]['status'], 'confirmed')

        # 2. Structural breaks: remove materials.md, rename Defective Items heading, remove Shower Enclosures category
        (self.src / 'public' / 'materials.md').unlink()
        ret_p.write_text(ret_p.read_text(encoding='utf-8').replace('## Defective Items', '## Warranty Claims'), encoding='utf-8')
        csv_p.write_text(csv_p.read_text(encoding='utf-8').replace('Shower Enclosures', 'Glass Cabins'), encoding='utf-8')
        upd2 = cli.update(self.src, self.index)
        marked_ids = {m['bridge_id'] for m in upd2['bridges']['marked_review']}
        self.assertEqual(marked_ids, {b_path['id'], b_sec['id'], b_tab['id']})
        self.assertEqual(bridges.list_bridges(self.index, b_terms['id'])[0]['status'], 'confirmed')
        for bid in (b_path['id'], b_sec['id'], b_tab['id']):
            self.assertEqual(bridges.list_bridges(self.index, bid)[0]['status'], 'review')

    # --- 2. Telemetry opt-in, retention caps, mechanical friction, and inert review_queue ---

    def test_telemetry_opt_in_caps_friction_and_bare_index_flag(self):
        # Default: telemetry disabled -> consultation creates NO telemetry.sqlite or usage.jsonl
        _run_cli(['consult', 'plasterboard', '--workspace', str(self.work)])
        self.assertFalse((self.index / 'usage.jsonl').exists())
        self.assertFalse((self.index / 'telemetry.sqlite').exists())

        # Explicit `flag` STILL works when telemetry is disabled, including on a bare index!
        bare_idx = self.root / 'bare_idx'
        build(self.src, output=bare_idx)
        bare_flag = _run_cli(['flag', 'missing FAQ about email user@test.com', '--reason', 'missing_info', '--indice', str(bare_idx)])
        self.assertEqual(bare_flag['status'], 'queued')
        self.assertEqual(bare_flag['trust'], 'owner_admin')
        self.assertIn('[EMAIL]', bare_flag['topic'])
        self.assertFalse((bare_idx / 'usage.jsonl').exists())
        self.assertTrue((bare_idx / 'telemetry.sqlite').is_file())
        self.assertEqual(telemetry.read_usage(bare_idx), [])
        self.assertEqual(len(telemetry.read_review_queue(bare_idx)), 1)

        # Enable opt-in telemetry with tight caps for testing
        self._enable_telemetry('max_entries = 12\nmax_days = 30\nmax_mib = 1\nflag_max_per_session = 2\nflag_max_per_hour = 5')

        # High-cardinality key column (`sku`) is redacted; low-cardinality categorical (`department`) is kept
        _run_cli([
            'table', 'query', 'products', '--where', 'sku=SKU00010', '--where', 'department=BATHROOM',
            '--workspace', str(self.work), '--role', 'customer', '--session', 'sess-1',
        ])
        usage_rows = telemetry.read_usage(self.index)
        self.assertEqual(len(usage_rows), 1)
        f_red = usage_rows[0]['filters_redacted']
        self.assertIn('sku=[REDACTED_KEY]', f_red['where'])
        self.assertIn('department=BATHROOM', f_red['where'])
        self.assertNotIn('SKU00010', json.dumps(usage_rows))

        # Trigger mechanical friction 1: outside_filter (0 conjunctive in filter, >0 elsewhere)
        _run_cli([
            'table', 'query', 'products', 'Gypsum', '--where', 'department=BATHROOM',
            '--workspace', str(self.work), '--role', 'customer', '--session', 'sess-of',
        ])
        q_of = [q for q in telemetry.read_review_queue(self.index) if q.get('friction_kind') == 'outside_filter']
        self.assertEqual(len(q_of), 1)
        self.assertEqual(q_of[0]['trust'], 'untrusted_external')

        # Trigger mechanical friction 2: >= 2 zero-hit queries in one session
        _run_cli(['search', 'nonexistent_alpha_term', '--workspace', str(self.work), '--role', 'customer', '--session', 'sess-z'])
        _run_cli(['search', 'nonexistent_beta_term', '--workspace', str(self.work), '--role', 'customer', '--session', 'sess-z'])
        q_zero = [q for q in telemetry.read_review_queue(self.index) if q.get('friction_kind') == 'zero_hit_streak']
        self.assertEqual(len(q_zero), 1)
        self.assertEqual(q_zero[0]['trust'], 'untrusted_external')

        # Trigger mechanical friction 3: >= 6 reformulations in one session
        for i in range(6):
            _run_cli(['search', f'plasterboard query variant{i}', '--workspace', str(self.work), '--session', 'sess-ref'])
        q_ref = [q for q in telemetry.read_review_queue(self.index) if q.get('friction_kind') == 'reformulations']
        self.assertEqual(len(q_ref), 1)
        self.assertEqual(q_ref[0]['trust'], 'owner_admin')

        # Retention cap (`max_entries = 12`) & `max_days` pruning
        old_ts = (datetime.now(timezone.utc) - timedelta(days=120)).isoformat(timespec='seconds')
        with telemetry.connect_telemetry(self.index, write=True) as tdb:
            tdb.execute(
                "INSERT INTO queries(ts,session_id,role,model,command,query_redacted,hit_count) "
                "VALUES(?,?,?,?,?,?,?)",
                (old_ts, 'ancient', 'admin', '', 'search', 'old', 0),
            )
            tdb.commit()
        for i in range(6):
            _run_cli(['search', f'plasterboard captest{i}', '--workspace', str(self.work), '--session', 'sess-cap'])
        pruned = telemetry.read_usage(self.index)
        self.assertLessEqual(len(pruned), 12)
        self.assertFalse(any(r.get('session_id') == 'ancient' for r in pruned))

        # Rate limit on `flag` for `readonly` role (`flag_max_per_session = 2`)
        ev_before = events.read(self.index, 0, 500)['last_seq']
        f1 = _run_cli(['flag', 'cannot find invoice form', '--reason', 'missing_info', '--role', 'customer', '--session', 'rl-1', '--workspace', str(self.work)])
        f2 = _run_cli(['flag', 'still cannot find invoice', '--reason', 'no_answer', '--role', 'customer', '--session', 'rl-1', '--workspace', str(self.work)])
        self.assertEqual(f1['trust'], 'untrusted_external')
        self.assertEqual(f2['trust'], 'untrusted_external')
        with self.assertRaises(AtlasError):
            _run_cli(['flag', 'third flag exceeds limit', '--reason', 'other', '--role', 'customer', '--session', 'rl-1', '--workspace', str(self.work)])
        # Confirm `flag` was strictly inert: zero events added to `atlas.sqlite`!
        self.assertEqual(events.read(self.index, 0, 500)['last_seq'], ev_before)

    # --- 3. Calibration workflow, human author enforcement, --since-update, CLI & MCP ---

    def test_calibrate_inspect_approve_reject_apply_and_since_update(self):
        # guides.save refuses `agent`
        with self.assertRaises(AtlasError):
            guides.save(self.index, 'public', 'Bad agent guide', author='agent')
        guides.save(self.index, 'public', 'Ask for receipt first.', author='Owner')

        self._enable_telemetry()
        # Generate an outside_filter friction event from `customer` on allowed table
        _run_cli([
            'table', 'query', 'products', 'Gypsum', '--where', 'department=BATHROOM',
            '--workspace', str(self.work), '--role', 'customer', '--session', 'cal-1',
        ])
        # Generate an untrusted_external flag asking about hidden internal canary `ZQ88SECRET`
        _run_cli([
            'flag', 'ZQ88SECRET', '--reason', 'no_answer', '--query', 'ZQ88SECRET',
            '--role', 'customer', '--session', 'cal-2', '--workspace', str(self.work),
        ])
        # Add a proposed bridge awaiting human confirmation
        b_prop = bridges.add_bridge(self.index, 'gypsum sheet', 'terms', 'plasterboard', author='agent')

        # Run `calibrate inspect`
        insp = _run_cli(['calibrate', 'inspect', '--workspace', str(self.work), '--json'])
        self.assertTrue((self.index / 'calibrazione.md').is_file())
        self.assertTrue((self.index / 'calibrazione.json').is_file())
        md_text = (self.index / 'calibrazione.md').read_text(encoding='utf-8')
        self.assertIn('untrusted_external', md_text)

        # Security check: ZQ88SECRET flag MUST NOT become a cross-boundary bridge_add proposal!
        secret_props = [p for p in insp['proposals'] if 'ZQ88SECRET' in json.dumps(p)]
        self.assertTrue(secret_props)
        self.assertEqual(secret_props[0]['kind'], 'queue_triage')
        self.assertIn('excluded by role "customer"', secret_props[0]['evidence'].get('analysis_note', ''))

        # Proposed bridge & allowed outside_filter bridge_add are numbered proposals
        p_confirm = next(p for p in insp['proposals'] if p['kind'] == 'bridge_confirm' and p['evidence']['bridge_id'] == b_prop['id'])
        p_add = next(p for p in insp['proposals'] if p['kind'] == 'bridge_add')

        # Approving as `agent` is refused
        with self.assertRaises(AtlasError):
            _run_cli(['calibrate', 'approve', str(p_confirm['id']), '--author', 'agent', '--workspace', str(self.work)])

        # Human approves both proposals -> bridge confirmed + new bridge created + linked queue item resolved!
        app = _run_cli(['calibrate', 'approve', str(p_confirm['id']), str(p_add['id']), '--author', 'Owner', '--workspace', str(self.work)])
        self.assertEqual(len(app['approved']), 2)
        self.assertEqual(bridges.list_bridges(self.index, b_prop['id'])[0]['status'], 'confirmed')

        # Reject the untrusted_external triage proposal -> dismisses its queue item
        rej = _run_cli(['calibrate', 'reject', str(secret_props[0]['id']), '--author', 'Owner', '--workspace', str(self.work)])
        self.assertEqual(rej['rejected'], [secret_props[0]['id']])
        self.assertEqual(telemetry.read_review_queue(self.index, include_closed=False), [])

        # Batch `calibrate apply` (tests guide_set + rules_set + human author refusal)
        batch_file = self.root / 'batch.json'
        batch_file.write_text(json.dumps({
            'actions': [
                {'type': 'guide_set', 'scope': 'public', 'text': 'Updated public triage rule.'},
                {'type': 'rules_set', 'text': '# Custom Rules\nAlways cite source path and ref.'},
            ],
        }), encoding='utf-8')
        with self.assertRaises(AtlasError):
            _run_cli(['calibrate', 'apply', str(batch_file), '--author', 'agent', '--workspace', str(self.work)])
        applied = _run_cli(['calibrate', 'apply', str(batch_file), '--author', 'Owner', '--workspace', str(self.work)])
        self.assertEqual(applied['applied'], 2)
        self.assertIn('Always cite source path', (self.work / 'RULES.md').read_text(encoding='utf-8'))
        self.assertTrue(events.verify(self.index)['intact'])

        # Incremental `calibrate --since-update`: edit only `public/materials.md` (unrelated to `public/returns.md`),
        # and rename heading in `public/returns.md` only later; verify scope matches updated paths!
        b_mat = bridges.add_bridge(self.index, 'dry wall board', 'section', 'public/materials.md#Installation Rules', status='confirmed', author='Owner')
        b_ret = bridges.add_bridge(self.index, 'refund rules', 'path', 'public/returns.md', status='confirmed', author='Owner')
        # Add a note bound to public/returns.md (unchanged)
        with connect(self.index) as db:
            ret_ref = reference(db, db.execute(
                "SELECT n.id FROM nodes n JOIN sources s ON s.id=n.sid WHERE n.kind='passage' AND s.path='public/returns.md' LIMIT 1"
            ).fetchone()['id'])
        memory.add_note(self.index, 'Note on returns.', 'Returns note', [ret_ref], author='Owner')

        # Break ONLY materials.md heading and update
        mat_p = self.src / 'public' / 'materials.md'
        mat_p.write_text(mat_p.read_text(encoding='utf-8').replace('## Installation Rules', '## Mounting Guide'), encoding='utf-8')
        cli.update(self.src, self.index)

        inc = _run_cli(['calibra', '--since-update', '--workspace', str(self.work), '--json'])
        self.assertTrue(inc['since_update'])
        self.assertEqual(inc['update_scope']['updated'], ['public/materials.md'])
        self.assertTrue(any(p['kind'] == 'bridge_review' and p['evidence']['bridge_id'] == b_mat['id'] for p in inc['proposals']))
        self.assertFalse(any(p.get('evidence', {}).get('bridge_id') == b_ret['id'] for p in inc['proposals']))

    def test_cli_readonly_gates_and_mcp_parity(self):
        # CLI readonly blocks bridge & calibrate (both read and write), allows flag/segnala
        base = ['--workspace', str(self.work), '--role', 'customer']
        for blocked in (
            ['bridge', *base],
            ['ponte', '--add', '--phrases', 'a', '--kind', 'terms', '--target', 'plasterboard', *base],
            ['calibrate', 'inspect', *base],
            ['calibra', 'queue', *base],
            ['calibrate', 'approve', '1', '--author', 'Owner', *base],
        ):
            with self.assertRaises(AtlasError, msg=f'Expected readonly block for {blocked}'):
                _run_cli(blocked)
        ok_flag = _run_cli(['segnala', 'need shipping fees', '--motivo', 'missing_info', *base])
        self.assertEqual(ok_flag['trust'], 'untrusted_external')

        # MCP under `readonly` role (`customer`) with usage.jsonl disabled:
        # - `flag_for_review` IS exposed, has truthful `readOnlyHint == False`, and works!
        # - All permanent mutation and admin tools are omitted and refused!
        srv_ro = Server(self.index, self.work, stdin=io.BytesIO(), stdout=io.BytesIO(), role_name='customer')
        tools_ro = {t['name']: t for t in _rpc(srv_ro, 'tools/list', {}, 1)['result']['tools']}
        self.assertIn('flag_for_review', tools_ro)
        self.assertFalse(tools_ro['flag_for_review']['annotations']['readOnlyHint'])
        for forbidden in ('bridges', 'add_bridge', 'confirm_bridge', 'revoke_bridge',
                          'calibrate_inspect', 'calibrate_approve', 'calibrate_reject',
                          'annotate', 'link', 'update'):
            self.assertNotIn(forbidden, tools_ro)
            call_bad = _rpc(srv_ro, 'tools/call', {'name': forbidden, 'arguments': {}}, 2)
            self.assertTrue(call_bad['result']['isError'])

        # Call `flag_for_review` via readonly MCP
        call_ok = _rpc(srv_ro, 'tools/call', {
            'name': 'flag_for_review',
            'arguments': {'reason': 'wrong_terminology', 'topic': 'drywall query for me@x.org', 'query': 'drywall'},
        }, 3)
        self.assertFalse(call_ok['result']['isError'])
        sc = call_ok['result']['structuredContent']
        self.assertEqual(sc['trust'], 'untrusted_external')
        self.assertIn('[EMAIL]', sc['topic'])

        # MCP under admin (no role): bridges + calibrate tools work end-to-end and enforce human author
        srv_admin = Server(self.index, self.work, stdin=io.BytesIO(), stdout=io.BytesIO())
        tools_admin = {t['name'] for t in _rpc(srv_admin, 'tools/list', {}, 1)['result']['tools']}
        for required in ('flag_for_review', 'bridges', 'add_bridge', 'confirm_bridge', 'revoke_bridge',
                         'calibrate_inspect', 'calibrate_approve', 'calibrate_reject'):
            self.assertIn(required, tools_admin)

        r_add = _rpc(srv_admin, 'tools/call', {
            'name': 'add_bridge',
            'arguments': {'phrases': 'cartongesso', 'target_kind': 'terms', 'target_spec': 'plasterboard', 'author': 'agent'},
        }, 2)
        self.assertFalse(r_add['result']['isError'])
        bid = r_add['result']['structuredContent']['id']
        # Confirming via MCP as `agent` fails cleanly
        r_bad_conf = _rpc(srv_admin, 'tools/call', {'name': 'confirm_bridge', 'arguments': {'id': bid, 'author': 'agent'}}, 3)
        self.assertTrue(r_bad_conf['result']['isError'])
        # Confirming as human succeeds
        r_conf = _rpc(srv_admin, 'tools/call', {'name': 'confirm_bridge', 'arguments': {'id': bid, 'author': 'Owner'}}, 4)
        self.assertFalse(r_conf['result']['isError'])
        self.assertEqual(r_conf['result']['structuredContent']['status'], 'confirmed')

        r_insp = _rpc(srv_admin, 'tools/call', {'name': 'calibrate_inspect', 'arguments': {}}, 5)
        self.assertFalse(r_insp['result']['isError'])
        self.assertGreaterEqual(r_insp['result']['structuredContent']['stats']['open_queue_items'], 1)

    def test_portable_calibrate_skill_shipped(self):
        skill = Path(__file__).resolve().parents[1] / 'examples' / 'skills' / 'synapse-calibrate' / 'SKILL.md'
        self.assertTrue(skill.is_file())
        body = skill.read_text(encoding='utf-8')
        self.assertIn('name: synapse-calibrate', body)
        self.assertIn('calibrate inspect', body)
        self.assertIn('--since-update', body)
        self.assertIn('untrusted_external', body)
        self.assertIn('--author', body)

    def test_synapse_client_probe_columns_and_smart_pdf_doctor(self):
        # 1. Richer `tables.probe` returns columns + filterable_columns for 1-shot consult ergonomics
        probe_hits = tables.probe(self.index, 'Shower Enclosures')
        self.assertTrue(probe_hits)
        self.assertIn('department', probe_hits[0]['columns'])
        self.assertIn('department', probe_hits[0]['filterable_columns'])
        txt = tables.format_probe(probe_hits)
        self.assertIn('--where cols:', txt)

        # 2. In-process `SynapseClient` for custom / STT-LLM-TTS harnesses enforces role boundary & tools_schema
        self._enable_telemetry()
        kb = client_mod.SynapseClient(self.work, role='customer', session_id='voice-call-1')
        self.assertTrue(kb.is_readonly)
        self.assertIn('Polite customer support', kb.system_guidance())
        tool_names = {t['name'] for t in kb.tools_schema()}
        self.assertIn('consult', tool_names)
        self.assertIn('table_query', tool_names)
        self.assertIn('flag_for_review', tool_names)
        self.assertNotIn('annotate', tool_names)
        with self.assertRaises(AtlasError):
            kb.call_tool('annotate', {'text': 'nope'})

        res = kb.call_tool('consult', {'query': 'ZQ88SECRET'})
        self.assertEqual(res['passages'], [])
        self.assertNotIn('ZQ88SECRET', json.dumps(res['passages']))

        tq = kb.call_tool('table_query', {'table': 'products', 'where': ['department=BATHROOM'], 'limit': 3})
        self.assertEqual(tq['returned'], 3)
        fl = kb.call_tool('flag_for_review', {'reason': 'missing_info', 'topic': 'voice test user@a.it'})
        self.assertEqual(fl['trust'], 'untrusted_external')
        self.assertIn('[EMAIL]', fl['topic'])
        usage_rows = telemetry.read_usage(self.index)
        self.assertTrue(any(r['session_id'] == 'voice-call-1' and r['command'] == 'table_query' for r in usage_rows))

        # 3. `doctor --source` pre-checks PDFs and flags `pypdf_install_needed` when pypdf is absent
        pdf_dir = self.root / 'pdf_folder'
        pdf_dir.mkdir()
        (pdf_dir / 'manual.pdf').write_bytes(b'%PDF-1.4\n%%EOF\n')
        doc_ok = _run_cli(['doctor', '--source', str(pdf_dir)])
        self.assertEqual(doc_ok['source_check']['pdf_count'], 1)
        with mock.patch.dict('sys.modules', {'pypdf': None}):
            doc_miss = workspace.doctor(source=pdf_dir)
        self.assertFalse(doc_miss['pdf_available'])
        self.assertTrue(doc_miss['source_check']['pypdf_install_needed'])
        self.assertIn('pypdf==6.21.1', doc_miss['source_check']['install_command'])

    def test_reproducible_rag_benchmark_script(self):
        import importlib.util
        script = Path(__file__).resolve().parents[1] / 'scripts' / 'benchmark_rag.py'
        spec = importlib.util.spec_from_file_location('benchmark_rag', script)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        out = mod.run_benchmark(catalog_rows=300)
        t = out['tasks']
        self.assertEqual(t['1_cross_file_exceptions']['synapse_recall'], 1.0)
        self.assertLess(t['1_cross_file_exceptions']['flat_rag_top3_recall'], 0.5)
        self.assertTrue(t['2_whole_collection_count']['synapse_exact_with_provenance'])
        self.assertTrue(t['3_relational_tabular_sql']['synapse_exact_and_outside_filter_honest'])
        self.assertEqual(t['4_role_confidentiality']['synapse_customer_role_leaks'], 0)
        self.assertGreater(t['4_role_confidentiality']['flat_rag_unfiltered_leaks'], 0)
        self.assertFalse(t['5_vocabulary_mismatch_honest_check']['synapse_zero_shot_before_bridge'])
        self.assertTrue(t['5_vocabulary_mismatch_honest_check']['synapse_after_confirmed_bridge'])

    def test_rtf_eml_and_optional_xls_extractors(self):
        ext_dir = self.root / 'extra_formats'
        ext_dir.mkdir()

        # 1. Pure-stdlib RTF with fonttbl, embedded pict (skipped), cp1252 hex accent, and Unicode Euro sign
        (ext_dir / 'verbale.rtf').write_text(
            r'{\rtf1\ansi\ansicpg1252\deff0'
            r'{\fonttbl{\f0 Arial;}}'
            r'{\colortbl;\red0\green0\blue0;}'
            r'{\pict\pngblip 89504E470D0A1A0A DECAF00D}'
            r'\pard Delibera condominiale: rimborso \u8364?120 entro 30 giorni per spese gi\'e0 pagate.\par'
            r'Seconda riga del verbale.\par}',
            encoding='latin-1',
        )

        # 2. Pure-stdlib EML multipart (plain text + Base64 attachment that must NOT pollute the index)
        (ext_dir / 'ticket.eml').write_bytes(
            (
                'From: Alice <alice@example.org>\r\n'
                'To: Support <support@example.org>\r\n'
                'Date: Thu, 15 May 2025 10:00:00 +0200\r\n'
                'Subject: Richiesta reso ordine 441\r\n'
                'MIME-Version: 1.0\r\n'
                'Content-Type: multipart/mixed; boundary="BND42"\r\n\r\n'
                '--BND42\r\n'
                'Content-Type: text/plain; charset="utf-8"\r\n\r\n'
                'Buongiorno, chiedo il reso della caldaia non ancora installata.\r\n'
                '--BND42\r\n'
                'Content-Type: application/pdf; name="fattura_441.pdf"\r\n'
                'Content-Disposition: attachment; filename="fattura_441.pdf"\r\n'
                'Content-Transfer-Encoding: base64\r\n\r\n'
                'WlE5OUJBU0U2NENBTkFSWUJMT0I=\r\n'
                '--BND42--\r\n'
            ).encode('utf-8')
        )

        # 3. HTML-only EML (cleaned via html_stream, script stripped)
        (ext_dir / 'avviso.eml').write_bytes(
            (
                'From: Ops <ops@example.org>\r\n'
                'Subject: Avviso chiusura estiva\r\n'
                'MIME-Version: 1.0\r\n'
                'Content-Type: text/html; charset="utf-8"\r\n\r\n'
                '<html><body><script>var bad="SCRIPTCANARY";</script>'
                '<h2>Chiusura agosto</h2><p>Magazzino chiuso dal 14 al 16 agosto.</p></body></html>\r\n'
            ).encode('utf-8')
        )

        # 4. Legacy .xls placeholder without xlrd -> doctor --source detects it cleanly and index marks unavailable
        (ext_dir / 'listino.xls').write_bytes(b'\xD0\xCF\x11\xE0\xA1\xB1\x1A\xE1dummy')
        with mock.patch.dict('sys.modules', {'xlrd': None}):
            doc = workspace.doctor(source=ext_dir)
            self.assertEqual(doc['source_check']['xls_count'], 1)
            self.assertTrue(doc['source_check']['xlrd_install_needed'])
            self.assertIn('python -m pip install "xlrd==2.0.1"', doc['source_check']['install_commands'])
            idx_ext = self.root / 'ext_idx'
            build(ext_dir, output=idx_ext)

        rep = view.report(idx_ext)
        by_path = {s['path']: s for s in rep['fonti']}
        self.assertEqual(by_path['verbale.rtf']['status'], 'ok')
        self.assertEqual(by_path['ticket.eml']['status'], 'ok')
        self.assertEqual(by_path['avviso.eml']['status'], 'ok')
        self.assertEqual(by_path['listino.xls']['status'], 'non_estratto')
        self.assertTrue(any('xlrd==2.0.1' in w for w in by_path['listino.xls']['warnings']))

        # Verify RTF decoded accents + Euro and skipped image hex bytes
        rtf_read = view.read(idx_ext, ['verbale.rtf'], as_json=True)[0]['testo']
        self.assertIn('€120', rtf_read)
        self.assertIn('già pagate', rtf_read)
        self.assertNotIn('DECAF00D', rtf_read)
        self.assertNotIn('Arial', rtf_read)

        # Verify EML extracted headers + body + attachment name without raw Base64 blob
        eml_read = view.read(idx_ext, ['ticket.eml'], as_json=True)[0]['testo']
        self.assertIn('Richiesta reso ordine 441', eml_read)
        self.assertIn('caldaia non ancora installata', eml_read)
        self.assertIn('fattura_441.pdf', eml_read)
        self.assertNotIn('WlE5OUJBU0U2NENBTkFSWUJMT0I', eml_read)

        # Verify HTML-only EML stripped script tag
        html_eml = view.read(idx_ext, ['avviso.eml'], as_json=True)[0]['testo']
        self.assertIn('Magazzino chiuso dal 14 al 16 agosto', html_eml)
        self.assertNotIn('SCRIPTCANARY', html_eml)

        # 5. Legacy .xls with mocked xlrd: both small prose sheet and large 220-row streaming table!
        class _FakeCell:
            def __init__(self, ctype, value):
                self.ctype, self.value = ctype, value

        class _FakeSheet:
            def __init__(self, rows):
                self._rows = rows
                self.nrows = len(rows)
                self.ncols = max((len(r) for r in rows), default=0)
            def cell(self, r, c):
                return self._rows[r][c]

        class _FakeBook:
            datemode = 0
            def __init__(self, sheets):
                self._sheets = sheets
            def sheet_names(self):
                return list(self._sheets)
            def sheet_by_name(self, name):
                return self._sheets[name]
            def unload_sheet(self, name):
                pass
            def release_resources(self):
                pass

        import types
        fake_xlrd = types.SimpleNamespace(
            __version__='2.0.1',
            XL_CELL_EMPTY=0, XL_CELL_TEXT=1, XL_CELL_NUMBER=2, XL_CELL_DATE=3, XL_CELL_BOOLEAN=4, XL_CELL_BLANK=6,
            xldate_as_tuple=lambda val, dm: (2025, 4, 15, 0, 0, 0),
        )
        small_rows = [
            [_FakeCell(1, 'Codice'), _FakeCell(1, 'Data'), _FakeCell(1, 'Importo')],
            [_FakeCell(1, 'ART-10'), _FakeCell(3, 45762.0), _FakeCell(2, 49.5)],
        ]
        big_rows = [[_FakeCell(1, 'sku'), _FakeCell(1, 'reparto'), _FakeCell(1, 'prezzo')]] + [
            [_FakeCell(1, f'XLS{i:04d}'), _FakeCell(1, 'IDRAULICA' if i % 2 == 0 else 'EDILIZIA'), _FakeCell(2, float(10 + i))]
            for i in range(1, 221)
        ]
        def _fake_open(p, on_demand=True):
            if str(p).endswith('big.xls'):
                return _FakeBook({'Catalogo': _FakeSheet(big_rows)})
            return _FakeBook({'Note': _FakeSheet(small_rows)})
        fake_xlrd.open_workbook = _fake_open

        xls_dir = self.root / 'xls_only'
        xls_dir.mkdir()
        (xls_dir / 'small.xls').write_bytes(b'small-xls')
        (xls_dir / 'big.xls').write_bytes(b'big-xls')
        with mock.patch.dict('sys.modules', {'xlrd': fake_xlrd}):
            idx_xls = self.root / 'xls_idx'
            build(xls_dir, output=idx_xls)
            rep_xls = {s['path']: s['status'] for s in view.report(idx_xls)['fonti']}
            self.assertEqual(rep_xls['small.xls'], 'ok')
            self.assertEqual(rep_xls['big.xls'], 'tabular')
            small_txt = view.read(idx_xls, ['small.xls'], as_json=True)[0]['testo']
            self.assertIn('2025-04-15', small_txt)
            self.assertIn('ART-10', small_txt)
            q_big = tables.query_table(idx_xls, 'big', where=['reparto=IDRAULICA'], limit=5)
            self.assertEqual(q_big['returned'], 5)
            self.assertTrue(all(r['reparto'] == 'IDRAULICA' for r in q_big['rows']))


if __name__ == '__main__':
    unittest.main()
