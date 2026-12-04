"""Deterministic unit, migration, compatibility, and security tests for v0.6.0 Step 3 (S3.1–S3.3)."""
from __future__ import annotations

from datetime import datetime, timezone
import io
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest import mock

from atlas_core import (
    cli,
    client as client_mod,
    consult as consult_mod,
    events,
    guides,
    index as index_mod,
    mcp_server,
    overview,
    roles,
    tables,
    view,
    workspace,
)
from atlas_core.common import AtlasError
from atlas_core.index import connect, meta
from atlas_core.mcp_server import Server
from tests.fixtures import put


def _run_cli(argv):
    args = cli.parser().parse_args(argv)
    return cli.run(args)


def _rpc(srv: Server, method: str, params=None, ident=1):
    buf = srv.stdout
    pos = buf.tell()
    srv.handle({'jsonrpc': '2.0', 'id': ident, 'method': method, 'params': params or {}})
    buf.seek(pos)
    return json.loads(buf.readline().decode('utf-8'))


def _filler(tag: str, words_count: int = 185) -> str:
    """Deterministic multi-sentence prose exceeding one compatto passage (160 words)."""
    return ' '.join(f'{tag}w{i}' for i in range(words_count)) + '.'


class S3SectionWindowsTests(unittest.TestCase):
    """S3.1: Bounded section-window FTS5, Tier 1.5, R1 live-first, role isolation, R4 fallback & migration."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='synapse_s3_secwin_')
        self.root = Path(self.tmp.name)
        self.src = self.root / 'docs'
        self.ws = self.root / 'ws'
        self.idx = self.ws / '_atlas'

        # 1. Live doc with a 3-passage section (2..4 -> 1 single section window):
        #    P1 has `heliosyn`; P2 has `kryonite` and `velarium`; P3 has filler.
        #    Also a 1-passage section (must create 0 windows) and a 6-passage section (>4 -> 5 sliding pairs).
        p1_small = 'The heliosyn protocol opens the calibration gate. ' + _filler('s1p1', 175)
        p2_small = 'Afterwards kryonite and velarium sensors stabilize readings. ' + _filler('s1p2', 175)
        p3_small = 'Final shutdown checks complete normally. ' + _filler('s1p3', 175)

        long_passages = [
            'First farfirst checkpoint begins here. ' + _filler('lp0', 175),
            'Second baseline segment continues. ' + _filler('lp1', 175),
            'Third transit segment continues. ' + _filler('lp2', 175),
            'Fourth cobaltite alloy check occurs here. ' + _filler('lp3', 175),
            'Fifth zirconium seal check follows immediately. ' + _filler('lp4', 175),
            'Sixth farlast archive step closes the run. ' + _filler('lp5', 175),
        ]

        put(
            self.src / 'live' / 'reactor.md',
            '# Reactor Manual\n\n'
            '## Short Summary\n\nSingle short paragraph with standalone note.\n\n'
            f'## Calibration Sequence\n\n{p1_small}\n\n{p2_small}\n\n{p3_small}\n\n'
            '## Extended Inspection\n\n' + '\n\n'.join(long_passages) + '\n',
        )

        # 2. Decoy live doc containing ONLY 2 of the 3 terms in a single passage (ANCHOR candidate, not conjunctive).
        put(
            self.src / 'live' / 'anchor_decoy.md',
            '# Partial Decoy\n\n## Partial Match\n\nThe heliosyn and kryonite telemetry logs are archived weekly.\n',
        )

        # 3. Headingless 6-passage document -> must produce exactly 5 sliding 2-passage seam windows.
        hl_passages = [
            'Headless alphahead entry starts here. ' + _filler('hl0', 175),
            'Headless midone entry continues. ' + _filler('hl1', 175),
            'Headless quartzseam entry appears here. ' + _filler('hl2', 175),
            'Headless topazseam entry appears right after. ' + _filler('hl3', 175),
            'Headless midtwo entry continues. ' + _filler('hl4', 175),
            'Headless omegatail entry ends here. ' + _filler('hl5', 175),
        ]
        put(self.src / 'live' / 'headless.txt', '\n\n'.join(hl_passages) + '\n')

        # 4. Snapshot copies in Backup/ with heavier repetition of the same split terms (R1 live-first test).
        for i in range(1, 5):
            snap_p1 = ('heliosyn ' * 6) + _filler(f'bp{i}a', 170)
            snap_p2 = ('kryonite velarium ' * 6) + _filler(f'bp{i}b', 170)
            put(
                self.src / 'Backup' / f'reactor_old_{i}.md',
                f'# Old Reactor {i}\n\n## Archived Calibration\n\n{snap_p1}\n\n{snap_p2}\n',
            )

        # 5. Internal doc with exclusive split terms for role visibility isolation test.
        sec_p1 = 'Restricted obsidiancode token issued internally. ' + _filler('sec1', 175)
        sec_p2 = 'Restricted ambervault clearance required next. ' + _filler('sec2', 175)
        put(
            self.src / 'internal' / 'secret_split.md',
            f'# Internal Vault\n\n## Restricted Procedure\n\n{sec_p1}\n\n{sec_p2}\n',
        )

        workspace.init_workspace(self.ws, source=self.src)
        roles.init_role(self.idx, 'customer', preset='external', exclude=['internal/**'], author='Alice')
        cli.update(self.src, self.idx)

    def tearDown(self):
        self.tmp.cleanup()

    def test_tier15_conjunctive_split_resolution_ranking_and_consult(self):
        # Single-passage `search` has ZERO conjunctive hits for the 3-term split query.
        with connect(self.idx) as db:
            direct = db.execute(
                'SELECT count(*) FROM search WHERE search MATCH ?',
                ('"heliosyn" AND "kryonite" AND "velarium"',),
            ).fetchone()[0]
            self.assertEqual(direct, 0)

        # Tier 1.5 resolves the 3-term split query and ranks strictly ahead of the 2-term ANCHOR decoy AND Backup/.
        res3 = view.find(self.idx, 'heliosyn kryonite velarium', limit=6, as_json=True)
        self.assertIn('sezione', res3['modalita'])
        self.assertGreaterEqual(res3['conjunctive_hits'], 1)
        self.assertEqual(res3['risultati'][0]['fonte'], 'live/reactor.md')
        # Highest-term child passage (P2 holds both kryonite and velarium, vs P1's single heliosyn) must be chosen!
        self.assertIn('kryonite', res3['risultati'][0]['estratto'].lower())
        self.assertIn('velarium', res3['risultati'][0]['estratto'].lower())
        # Live reactor.md strictly precedes Backup/ copies (R1 live-first).
        live_idx = [i for i, r in enumerate(res3['risultati']) if r['fonte'] == 'live/reactor.md'][0]
        snap_idxs = [i for i, r in enumerate(res3['risultati']) if r['fonte'].startswith('Backup/')]
        for si in snap_idxs:
            self.assertLess(live_idx, si)

        # Tie case (1 term in P1, 1 term in P2): earliest child passage (`lead_passage`) wins.
        res2 = view.find(self.idx, 'heliosyn velarium', limit=3, as_json=True)
        self.assertEqual(res2['risultati'][0]['fonte'], 'live/reactor.md')
        self.assertIn('heliosyn', res2['risultati'][0]['estratto'].lower())

        # Prefix variant Tier 1.5 resolves inflected terms across adjacent passages.
        res_pref = view.find(self.idx, 'heliosyns velariums', limit=3, as_json=True)
        self.assertEqual(res_pref['risultati'][0]['fonte'], 'live/reactor.md')
        self.assertIn('VARIANTI', res_pref['modalita'])

        # `consult` on the split query returns the enclosing section containing BOTH split terms.
        c = consult_mod.consult(self.idx, 'heliosyn kryonite velarium', limit=2, budget=12000, as_json=True)
        self.assertTrue(c['passages'])
        top_text = c['passages'][0]['testo'].lower()
        self.assertIn('heliosyn', top_text)
        self.assertIn('velarium', top_text)

    def test_sliding_windows_on_long_and_headingless_sections(self):
        with connect(self.idx) as db:
            # Verify window counts for live/reactor.md:
            # - Short Summary (1 passage) -> 0 windows
            # - Calibration Sequence (3 passages, 2..4) -> 1 window
            # - Extended Inspection (6 passages, >4) -> 5 sliding 2-passage windows
            r_sid = db.execute("SELECT id FROM sources WHERE path='live/reactor.md'").fetchone()[0]
            r_wins = db.execute('SELECT * FROM section_windows WHERE sid=? ORDER BY start', (r_sid,)).fetchall()
            cal_node = db.execute("SELECT id FROM nodes WHERE sid=? AND title='Calibration Sequence'", (r_sid,)).fetchone()[0]
            ext_node = db.execute("SELECT id FROM nodes WHERE sid=? AND title='Extended Inspection'", (r_sid,)).fetchone()[0]
            short_node = db.execute("SELECT id FROM nodes WHERE sid=? AND title='Short Summary'", (r_sid,)).fetchone()[0]
            self.assertEqual(sum(1 for w in r_wins if w['section_node'] == short_node), 0)
            cal_passages = db.execute(
                "SELECT id, start, end FROM nodes WHERE sid=? AND kind='passage' AND start>=? AND end<=? ORDER BY start",
                (r_sid,
                 db.execute('SELECT start FROM nodes WHERE id=?', (cal_node,)).fetchone()[0],
                 db.execute('SELECT end FROM nodes WHERE id=?', (cal_node,)).fetchone()[0]),
            ).fetchall()
            self.assertGreaterEqual(len(cal_passages), 2)
            self.assertLessEqual(len(cal_passages), 4)
            cal_wins = [w for w in r_wins if w['section_node'] == cal_node]
            self.assertEqual(len(cal_wins), 1)
            self.assertEqual(
                (cal_wins[0]['lead_passage'], cal_wins[0]['start'], cal_wins[0]['end']),
                (cal_passages[0]['id'], cal_passages[0]['start'], cal_passages[-1]['end']),
            )
            ext_passages = db.execute(
                "SELECT id, start, end FROM nodes WHERE sid=? AND kind='passage' AND start>=? AND end<=? ORDER BY start",
                (r_sid,
                 db.execute('SELECT start FROM nodes WHERE id=?', (ext_node,)).fetchone()[0],
                 db.execute('SELECT end FROM nodes WHERE id=?', (ext_node,)).fetchone()[0]),
            ).fetchall()
            self.assertGreater(len(ext_passages), 4)
            ext_wins = [w for w in r_wins if w['section_node'] == ext_node]
            self.assertEqual(len(ext_wins), len(ext_passages) - 1)
            self.assertEqual(
                [(w['lead_passage'], w['start'], w['end']) for w in ext_wins],
                [(ext_passages[i]['id'], ext_passages[i]['start'], ext_passages[i + 1]['end'])
                 for i in range(len(ext_passages) - 1)],
            )

            # Headingless >4-passage file -> exact N-1 sliding 2-passage seam windows.
            h_sid = db.execute("SELECT id FROM sources WHERE path='live/headless.txt'").fetchone()[0]
            h_passages = db.execute(
                "SELECT id, start, end FROM nodes WHERE sid=? AND kind='passage' ORDER BY start",
                (h_sid,),
            ).fetchall()
            self.assertGreater(len(h_passages), 4)
            h_wins = db.execute('SELECT * FROM section_windows WHERE sid=? ORDER BY start', (h_sid,)).fetchall()
            self.assertEqual(len(h_wins), len(h_passages) - 1)
            self.assertEqual(
                [(w['lead_passage'], w['start'], w['end']) for w in h_wins],
                [(h_passages[i]['id'], h_passages[i]['start'], h_passages[i + 1]['end'])
                 for i in range(len(h_passages) - 1)],
            )

        # Adjacent seam in >4-passage section (`lp3` + `lp4`) matches via Tier 1.5!
        adj = view.find(self.idx, 'cobaltite zirconium', limit=3, as_json=True)
        self.assertEqual(adj['risultati'][0]['fonte'], 'live/reactor.md')
        self.assertGreaterEqual(adj['conjunctive_hits'], 1)

        # Adjacent seam in headingless file (`hl2` + `hl3`) matches via Tier 1.5!
        hl_adj = view.find(self.idx, 'quartzseam topazseam', limit=3, as_json=True)
        self.assertEqual(hl_adj['risultati'][0]['fonte'], 'live/headless.txt')
        self.assertGreaterEqual(hl_adj['conjunctive_hits'], 1)

        # Distant passages (`lp0` vs `lp5`, or `hl0` vs `hl5`) do NOT match conjunctively in `search_sections`!
        distant = view.find(self.idx, 'farfirst farlast', limit=3, as_json=True)
        self.assertEqual(distant['conjunctive_hits'], 0)
        hl_dist = view.find(self.idx, 'alphahead omegatail', limit=3, as_json=True)
        self.assertEqual(hl_dist['conjunctive_hits'], 0)

    def test_tier15_respects_snapshot_scope_and_role_visibility(self):
        # Explicit scope inside Backup/ searches snapshot windows directly (R1).
        snap_scoped = view.find(self.idx, 'heliosyn kryonite velarium', scope='Backup', limit=3, as_json=True)
        self.assertTrue(snap_scoped['risultati'])
        self.assertTrue(all(r['fonte'].startswith('Backup/') for r in snap_scoped['risultati']))

        # Admin sees internal split match; external role (`exclude=['internal/**']`) gets 0 hits and no outside_filter leak.
        admin_res = view.find(self.idx, 'obsidiancode ambervault', limit=3, as_json=True)
        self.assertEqual(admin_res['risultati'][0]['fonte'], 'internal/secret_split.md')

        cust = roles.load_role(self.idx, 'customer')
        cust_res = view.find(self.idx, 'obsidiancode ambervault', limit=3, as_json=True, role=cust)
        self.assertEqual(cust_res['risultati'], [])
        self.assertEqual(cust_res['conjunctive_hits'], 0)
        cust_scoped = view.find(self.idx, 'obsidiancode ambervault', scope='live', limit=3, as_json=True, role=cust)
        self.assertEqual(cust_scoped['risultati'], [])
        self.assertIsNone(cust_scoped['outside_filter'])

    def test_r4_sqlite_below_343_fallback_and_incremental_deletes(self):
        # Native SQLite >= 3.43 uses content='', contentless_delete=1
        with connect(self.idx) as db:
            native_ddl = db.execute("SELECT sql FROM sqlite_master WHERE name='search_sections'").fetchone()[0]
        if sqlite3.sqlite_version_info >= (3, 43, 0):
            self.assertIn('contentless_delete=1', native_ddl)

        # Simulate SQLite 3.42.0 (< 3.43, Constraint R4): must fall back to standard FTS5 so DELETE never fails.
        ws_old = self.root / 'ws_old_sqlite'
        src_old = self.root / 'docs_old_sqlite'
        idx_old = ws_old / '_atlas'
        put(
            src_old / 'guide.md',
            '# Legacy SQLite Doc\n\n## Dual Passages\n\n'
            + 'Initial moonstone phase begins. ' + _filler('m1', 175) + '\n\n'
            + 'Subsequent sunstone phase ends. ' + _filler('m2', 175) + '\n',
        )
        workspace.init_workspace(ws_old, source=src_old)

        with mock.patch.object(index_mod, '_supports_contentless_delete', return_value=False):
            cli.update(src_old, idx_old)
            with connect(idx_old) as db:
                fallback_ddl = db.execute("SELECT sql FROM sqlite_master WHERE name='search_sections'").fetchone()[0]
            self.assertNotIn('contentless_delete', fallback_ddl)
            self.assertNotIn("content=''", fallback_ddl)

            hit1 = view.find(idx_old, 'moonstone sunstone', limit=3, as_json=True)
            self.assertEqual(hit1['risultati'][0]['fonte'], 'guide.md')
            self.assertGreaterEqual(hit1['conjunctive_hits'], 1)

            # Incremental edit -> DELETE old search_sections rows & INSERT new ones cleanly.
            put(
                src_old / 'guide.md',
                '# Legacy SQLite Doc\n\n## Dual Passages\n\n'
                + 'Updated starlight phase begins. ' + _filler('m3', 175) + '\n\n'
                + 'Subsequent nebula phase ends. ' + _filler('m4', 175) + '\n',
            )
            cli.update(src_old, idx_old)
            self.assertEqual(view.find(idx_old, 'moonstone sunstone', limit=3, as_json=True)['conjunctive_hits'], 0)
            hit2 = view.find(idx_old, 'starlight nebula', limit=3, as_json=True)
            self.assertEqual(hit2['risultati'][0]['fonte'], 'guide.md')
            self.assertGreaterEqual(hit2['conjunctive_hits'], 1)

            # Removal -> DELETE remaining search_sections rows cleanly.
            (src_old / 'guide.md').unlink()
            cli.update(src_old, idx_old)
            with connect(idx_old) as db:
                self.assertEqual(db.execute('SELECT count(*) FROM section_windows').fetchone()[0], 0)
                self.assertEqual(db.execute('SELECT count(*) FROM search_sections').fetchone()[0], 0)

    def test_v05_readonly_compat_and_in_place_migration_without_reextraction(self):
        with connect(self.idx) as db:
            before_rows = [
                tuple(r) for r in db.execute(
                    'SELECT sid, section_node, lead_passage, start, end FROM section_windows ORDER BY sid, start, end'
                ).fetchall()
            ]
        # Simulate an unmigrated v0.5 index: drop section_windows, search_sections, and meta key.
        with connect(self.idx, write=True) as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('DROP TABLE IF EXISTS search_sections')
            db.execute('DROP TABLE IF EXISTS section_windows')
            db.execute("DELETE FROM meta WHERE key='section_windows_version'")
            db.commit()

        # Read-only search works cleanly without OperationalError (Tier 1.5 skipped safely).
        pre = view.find(self.idx, 'heliosyn kryonite velarium', limit=3, as_json=True)
        self.assertEqual(pre['conjunctive_hits'], 0)

        # In-place migration via `update`: zero re-extraction of sources!
        migrated = cli.update(self.src, self.idx)
        self.assertEqual(migrated['aggiornati'], 0)
        self.assertEqual(migrated['nuovi'], 0)
        self.assertEqual(migrated['invariati'], migrated['fonti'])

        with connect(self.idx) as db:
            self.assertEqual(meta(db, 'section_windows_version'), index_mod.SECTION_WINDOWS_VERSION)
            after_rows = [
                tuple(r) for r in db.execute(
                    'SELECT sid, section_node, lead_passage, start, end FROM section_windows ORDER BY sid, start, end'
                ).fetchall()
            ]
            self.assertEqual(after_rows, before_rows)
            win_count = len(after_rows)
            self.assertGreater(win_count, 0)

        # Split conjunctive query immediately succeeds via Tier 1.5 after migration.
        post = view.find(self.idx, 'heliosyn kryonite velarium', limit=3, as_json=True)
        self.assertEqual(post['risultati'][0]['fonte'], 'live/reactor.md')
        self.assertGreaterEqual(post['conjunctive_hits'], 1)

        # Second update is idempotent.
        again = cli.update(self.src, self.idx)
        self.assertEqual((again['aggiornati'], again['nuovi']), (0, 0))
        with connect(self.idx) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM section_windows').fetchone()[0], win_count)


class S3AlertsGuidanceAndToolsetTests(unittest.TestCase):
    """S3.2 (expiring alerts, --for-role R5, guidance in table/overview) & S3.3 (--toolset)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='synapse_s3_s32_s33_')
        self.root = Path(self.tmp.name)
        self.src = self.root / 'docs'
        self.ws = self.root / 'ws'
        self.idx = self.ws / '_atlas'

        put(self.src / 'public' / 'returns.md', '---\nstatus: stable\n---\n\n# Returns\n\nStandard return window is 30 days.\n')
        put(self.src / 'internal' / 'runbook.md', '---\nstatus: internal\n---\n\n# Runbook\n\nInternal secret escalation code ZQ88.\n')
        rows = ['sku,name,category,price'] + [f'SKU{i:04d},Widget {i},Hardware,{10 + i}.00' for i in range(1, 221)]
        put(self.src / 'catalog' / 'items.csv', '\n'.join(rows) + '\n')

        workspace.init_workspace(self.ws, source=self.src)
        cli.update(self.src, self.idx)

        # External role WITHOUT initial --rules-file (rules_file == "") and workspace_guides = False (Constraint R5!).
        roles.init_role(
            self.idx, 'customer', preset='external',
            exclude=['internal/**'], voice='Concise external support.', author='Alice',
        )
        # Team role with workspace_guides = True.
        roles.init_role(
            self.idx, 'operator', preset='team',
            exclude=['internal/**'], voice='Internal desk agent.', author='Alice',
        )

    def tearDown(self):
        self.tmp.cleanup()

    def test_expiring_alerts_validation_read_filtering_for_role_r5_and_clear_expired(self):
        # 1. Human-author and argument guardrails.
        with self.assertRaises(AtlasError):
            _run_cli(['guide', '--workspace', str(self.ws), '--alert', 'Agent alert',
                      '--expires', '2099-01-01T00:00:00Z', '--author', 'agent'])
        with self.assertRaises(AtlasError):
            _run_cli(['guide', '--workspace', str(self.ws), '--alert', 'Missing expiry', '--author', 'Alice'])
        with self.assertRaises(AtlasError):
            _run_cli(['guide', '--workspace', str(self.ws), '--expires', '2099-01-01T00:00:00Z', '--author', 'Alice'])
        with self.assertRaises(AtlasError):
            _run_cli(['guide', '--workspace', str(self.ws), '--alert', 'Naive tz',
                      '--expires', '2099-01-01T12:00:00', '--author', 'Alice'])
        with self.assertRaises(AtlasError):
            _run_cli(['guide', 'catalog', '--workspace', str(self.ws), '--alert', 'Conflict',
                      '--expires', '2099-01-01T00:00:00Z', '--for-role', 'customer', '--author', 'Alice'])
        # Readonly role cannot mutate alerts or clear expired alerts.
        with self.assertRaises(AtlasError):
            _run_cli(['guide', '--workspace', str(self.ws), '--role', 'customer',
                      '--alert', 'Sneaky', '--expires', '2099-01-01T00:00:00Z', '--author', 'Alice'])
        with self.assertRaises(AtlasError):
            _run_cli(['guide', '--workspace', str(self.ws), '--role', 'customer',
                      '--clear-expired', '--author', 'Alice'])

        # 2. Permanent root & catalog guides + active & expired operational alerts (English & Italian flags).
        guides.save(self.idx, 'root', 'ROOT_BASE_GUIDE: always ask account tier.', author='Alice')
        guides.save(self.idx, 'catalog', 'CATALOG_BRANCH_GUIDE: prices are EUR ex-VAT.', author='Alice')

        res_root_active = _run_cli([
            'guide', '--workspace', str(self.ws),
            '--alert', 'ROOT_ACTIVE_ALERT: warehouse audit active.',
            '--expires', '2099-06-01T12:00:00Z', '--author', 'Alice',
        ])
        self.assertTrue(res_root_active['active'])
        res_root_exp = _run_cli([
            'guida', '--workspace', str(self.ws),
            '--avviso', 'ROOT_EXPIRED_ALERT: old outage.',
            '--scadenza', '2020-01-01T00:00:00Z', '--author', 'Alice',
        ])
        self.assertFalse(res_root_exp['active'])

        # Alert-only folder guide (`public`) with only an expired alert -> silently invisible at read time!
        _run_cli([
            'guide', 'public', '--workspace', str(self.ws),
            '--alert', 'PUBLIC_EXPIRED_ONLY', '--expires', '2020-05-01', '--author', 'Alice',
        ])
        pub_chain = guides.show(self.idx, 'public')
        self.assertEqual([g['scope'] for g in pub_chain['items']], ['root'])
        self.assertIn('ROOT_ACTIVE_ALERT', pub_chain['items'][0]['text'])
        self.assertNotIn('ROOT_EXPIRED_ALERT', pub_chain['items'][0]['text'])
        self.assertNotIn('synapse-alert', pub_chain['items'][0]['text'])
        self.assertNotIn('PUBLIC_EXPIRED_ONLY', json.dumps(pub_chain))

        # 3. Constraint R5: persistent client/MCP server already open on `external` role (`customer`, workspace_guides=False,
        #    rules_file="") picks up `--for-role customer` alert immediately on the next turn without restart!
        kb_ext = client_mod.SynapseClient(self.ws, role='customer')
        srv_ext = Server(self.idx, self.ws, stdin=io.BytesIO(), stdout=io.BytesIO(), role_name='customer')

        res_role_act = _run_cli([
            'guide', '--workspace', str(self.ws), '--for-role', 'customer',
            '--alert', 'EXT_ACTIVE_ALERT: checkout maintenance until 18:00 UTC.',
            '--expires', '2099-12-31T18:00:00Z', '--author', 'Alice',
        ])
        self.assertEqual(res_role_act['target'], 'role:customer')
        self.assertTrue((self.ws / 'roles' / 'customer.md').is_file())
        _run_cli([
            'guida', '--workspace', str(self.ws), '--per-ruolo', 'customer',
            '--avviso', 'EXT_EXPIRED_ALERT: yesterday incident.',
            '--scadenza', '2020-01-01T00:00:00Z', '--author', 'Alice',
        ])

        # Verify `guide_alert_added` events are recorded in the hash-chained journal.
        ev_kinds = [e['kind'] for e in events.read(self.idx)['events']]
        self.assertGreaterEqual(ev_kinds.count('guide_alert_added'), 5)
        self.assertTrue(events.verify(self.idx)['intact'])

        # Persistent `customer` client & MCP immediately see EXT_ACTIVE_ALERT, never EXT_EXPIRED_ALERT,
        # and never leak ROOT_BASE_GUIDE or ROOT_ACTIVE_ALERT (workspace_guides = False)!
        ext_sys = kb_ext.system_guidance()
        self.assertIn('EXT_ACTIVE_ALERT', ext_sys)
        self.assertNotIn('EXT_EXPIRED_ALERT', ext_sys)
        self.assertNotIn('ROOT_BASE_GUIDE', ext_sys)
        self.assertNotIn('ROOT_ACTIVE_ALERT', ext_sys)

        ext_tq = kb_ext.table_query('items', 'Widget', limit=3)
        ext_gtxt = json.dumps(ext_tq['guidance'])
        self.assertIn('EXT_ACTIVE_ALERT', ext_gtxt)
        self.assertNotIn('EXT_EXPIRED_ALERT', ext_gtxt)
        self.assertNotIn('ROOT_BASE_GUIDE', ext_gtxt)
        self.assertNotIn('CATALOG_BRANCH_GUIDE', ext_gtxt)

        mcp_tc = _rpc(srv_ext, 'tools/call', {'name': 'table_count', 'arguments': {'table': 'items'}}, 1)
        self.assertFalse(mcp_tc['result']['isError'])
        mcp_tc_g = json.dumps(mcp_tc['result']['structuredContent']['guidance'])
        self.assertIn('EXT_ACTIVE_ALERT', mcp_tc_g)
        self.assertNotIn('ROOT_BASE_GUIDE', mcp_tc_g)

        # 4. `--clear-expired` for role and workspace-wide sweep (both EN & IT flags).
        clr_role = _run_cli(['guide', '--workspace', str(self.ws), '--clear-expired', '--for-role', 'customer', '--author', 'Alice'])
        self.assertEqual(clr_role['removed'], 1)
        self.assertEqual(clr_role['files'], ['role:customer'])
        cust_md = (self.ws / 'roles' / 'customer.md').read_text(encoding='utf-8')
        self.assertIn('EXT_ACTIVE_ALERT', cust_md)
        self.assertNotIn('EXT_EXPIRED_ALERT', cust_md)

        clr_all = _run_cli(['guida', '--workspace', str(self.ws), '--pulisci-scaduti', '--author', 'Alice'])
        self.assertEqual(clr_all['removed'], 2)
        self.assertFalse((self.ws / 'guides' / 'public' / 'GUIDE.md').exists())
        root_md = (self.ws / 'guides' / 'GUIDE.md').read_text(encoding='utf-8')
        self.assertIn('ROOT_BASE_GUIDE', root_md)
        self.assertIn('ROOT_ACTIVE_ALERT', root_md)
        self.assertNotIn('ROOT_EXPIRED_ALERT', root_md)
        self.assertIn('guide_alerts_cleared', [e['kind'] for e in events.read(self.idx)['events']])

        # 5. Deterministic expiry boundary test with explicit `now`: once `now >= expires`, alert vanishes silently.
        role_cust = roles.load_role(self.idx, 'customer')
        future_after = datetime(2100, 1, 1, 0, 0, tzinfo=timezone.utc)
        g_after = role_cust.guidance_item(now=future_after)
        self.assertNotIn('EXT_ACTIVE_ALERT', g_after['text'])
        self.assertIn('Concise external support.', g_after['text'])

    def test_guidance_attached_to_table_query_table_count_and_overview_with_no_guide(self):
        guides.save(self.idx, 'root', 'ROOT_POLICY_RULE', author='Alice')
        guides.save(self.idx, 'catalog', 'CATALOG_PRICE_RULE', author='Alice')
        guides.add_alert(self.idx, '', 'EXT_ROLE_NOTICE', '2099-01-01T00:00:00Z', author='Alice', for_role='customer')

        # Owner CLI text & JSON: `table query`, `table count`, `overview`, `overview fields` all carry guidance.
        tq_txt = _run_cli(['table', 'query', 'items', 'Widget', '--workspace', str(self.ws)])
        self.assertTrue(tq_txt.startswith('[WORKSPACE GUIDANCE'))
        self.assertIn('ROOT_POLICY_RULE', tq_txt)
        self.assertIn('CATALOG_PRICE_RULE', tq_txt)

        tq_nog = _run_cli(['table', 'query', 'items', 'Widget', '--workspace', str(self.ws), '--no-guide'])
        self.assertNotIn('WORKSPACE GUIDANCE', tq_nog)
        tq_nog_json = _run_cli(['table', 'query', 'items', 'Widget', '--workspace', str(self.ws), '--no-guide', '--json'])
        self.assertIsNone(tq_nog_json['guidance'])

        tc_txt = _run_cli(['table', 'count', 'items', '--workspace', str(self.ws)])
        self.assertTrue(tc_txt.startswith('[WORKSPACE GUIDANCE'))
        self.assertIn('ROOT_POLICY_RULE', tc_txt)
        self.assertIn('CATALOG_PRICE_RULE', tc_txt)

        tc_nog = _run_cli(['table', 'count', 'items', '--workspace', str(self.ws), '--no-guide'])
        self.assertNotIn('WORKSPACE GUIDANCE', tc_nog)

        ov_txt = _run_cli(['overview', '--workspace', str(self.ws)])
        self.assertTrue(ov_txt.startswith('[WORKSPACE GUIDANCE'))
        self.assertIn('ROOT_POLICY_RULE', ov_txt)

        ov_cat = _run_cli(['overview', 'sources', '--scope', 'catalog', '--workspace', str(self.ws), '--json'])
        self.assertEqual([g['scope'] for g in ov_cat['guidance']['items']], ['root', 'catalog'])

        ov_nog = _run_cli(['overview', '--workspace', str(self.ws), '--no-guide'])
        self.assertNotIn('WORKSPACE GUIDANCE', ov_nog)
        ov_facet_nog = _run_cli(['overview', 'fields', '--workspace', str(self.ws), '--no-guide'])
        self.assertNotIn('WORKSPACE GUIDANCE', ov_facet_nog)

        # Respects role [exposure]: `external` gets role:customer only, never ROOT_POLICY_RULE or CATALOG_PRICE_RULE.
        ov_ext = _run_cli(['overview', '--workspace', str(self.ws), '--role', 'customer', '--json'])
        self.assertEqual([g['scope'] for g in ov_ext['guidance']['items']], ['role:customer'])
        self.assertIn('EXT_ROLE_NOTICE', ov_ext['guidance']['items'][0]['text'])
        self.assertNotIn('ROOT_POLICY_RULE', json.dumps(ov_ext['guidance']))

        # `team` role (`workspace_guides=True`) gets role:operator + root + catalog.
        tq_team = _run_cli(['table', 'query', 'items', 'Widget', '--workspace', str(self.ws), '--role', 'operator', '--json'])
        self.assertEqual([g['scope'] for g in tq_team['guidance']['items']], ['role:operator', 'root', 'catalog'])

    def test_toolset_minimal_consult_full_intersected_with_role_on_mcp_and_client(self):
        expected_minimal = {'consult', 'read', 'table_query', 'table_count', 'overview', 'flag_for_review'}
        expected_consult = expected_minimal | {'table_list', 'table_schema', 'explore'}

        # CLI parser accepts `--toolset` on both `serve` and `servi`
        self.assertEqual(cli.parser().parse_args(['serve', '--toolset', 'minimal']).toolset, 'minimal')
        self.assertEqual(cli.parser().parse_args(['servi', '--toolset', 'consult']).toolset, 'consult')
        self.assertEqual(cli.parser().parse_args(['serve']).toolset, 'full')

        # Invalid toolset raises AtlasError on Server and SynapseClient
        with self.assertRaises(AtlasError):
            Server(self.idx, self.ws, toolset='invalid')
        with self.assertRaises(AtlasError):
            client_mod.SynapseClient(self.ws, toolset='invalid')

        # 1. MCP Server without role (admin): toolset shrinks tool list accurately
        srv_min = Server(self.idx, self.ws, stdin=io.BytesIO(), stdout=io.BytesIO(), toolset='minimal')
        names_min = {t['name'] for t in _rpc(srv_min, 'tools/list', {}, 1)['result']['tools']}
        self.assertEqual(names_min, expected_minimal)
        self.assertEqual(len(names_min), 6)
        disallowed_call = _rpc(srv_min, 'tools/call', {'name': 'explore', 'arguments': {}}, 2)
        self.assertTrue(disallowed_call['result']['isError'])
        self.assertIn('Unknown or disallowed tool', disallowed_call['result']['content'][0]['text'])

        srv_con = Server(self.idx, self.ws, stdin=io.BytesIO(), stdout=io.BytesIO(), toolset='consult')
        names_con = {t['name'] for t in _rpc(srv_con, 'tools/list', {}, 1)['result']['tools']}
        self.assertEqual(names_con, expected_consult)
        self.assertEqual(len(names_con), 9)
        disallowed_search = _rpc(srv_con, 'tools/call', {'name': 'search', 'arguments': {'query': 'return'}}, 2)
        self.assertTrue(disallowed_search['result']['isError'])

        srv_full_admin = Server(self.idx, self.ws, stdin=io.BytesIO(), stdout=io.BytesIO(), toolset='full')
        names_full_admin = {t['name'] for t in _rpc(srv_full_admin, 'tools/list', {}, 1)['result']['tools']}
        self.assertTrue({'annotate', 'update', 'bridges', 'calibrate_inspect', 'search'} <= names_full_admin)

        # 2. MCP Server with `readonly` role (`customer`): toolset NEVER expands role permissions!
        srv_ro_full = Server(self.idx, self.ws, stdin=io.BytesIO(), stdout=io.BytesIO(), role_name='customer', toolset='full')
        names_ro_full = {t['name'] for t in _rpc(srv_ro_full, 'tools/list', {}, 1)['result']['tools']}
        for forbidden in ('annotate', 'link', 'update', 'bridges', 'add_bridge', 'events', 'notes', 'study'):
            self.assertNotIn(forbidden, names_ro_full)
        self.assertTrue(expected_consult <= names_ro_full)

        srv_ro_min = Server(self.idx, self.ws, stdin=io.BytesIO(), stdout=io.BytesIO(), role_name='customer', toolset='minimal')
        names_ro_min = {t['name'] for t in _rpc(srv_ro_min, 'tools/list', {}, 1)['result']['tools']}
        self.assertEqual(names_ro_min, expected_minimal)
        # Allowed tool executes cleanly under readonly + minimal and still enforces role isolation.
        ok_call = _rpc(srv_ro_min, 'tools/call', {'name': 'consult', 'arguments': {'query': 'return window'}}, 2)
        self.assertFalse(ok_call['result']['isError'])
        self.assertNotIn('ZQ88', json.dumps(ok_call))
        # Disallowed tool under minimal fails cleanly.
        bad_call = _rpc(srv_ro_min, 'tools/call', {'name': 'table_list', 'arguments': {}}, 3)
        self.assertTrue(bad_call['result']['isError'])

        srv_ro_con = Server(self.idx, self.ws, stdin=io.BytesIO(), stdout=io.BytesIO(), role_name='customer', toolset='consult')
        names_ro_con = {t['name'] for t in _rpc(srv_ro_con, 'tools/list', {}, 1)['result']['tools']}
        self.assertEqual(names_ro_con, expected_consult)

        # 3. `SynapseClient`: `tools_schema()` and `call_tool()` match MCP toolset + role intersection!
        for role_arg in (None, 'customer'):
            kb_min = client_mod.SynapseClient(self.ws, role=role_arg, toolset='minimal')
            self.assertEqual({t['name'] for t in kb_min.tools_schema()}, expected_minimal)
            with self.assertRaises(AtlasError):
                kb_min.call_tool('explore', {})
            with self.assertRaises(AtlasError):
                kb_min.call_tool('search', {'query': 'return'})
            self.assertTrue(kb_min.call_tool('table_count', {'table': 'items'})['count'] == 220)

            kb_con = client_mod.SynapseClient(self.ws, role=role_arg, toolset='consult')
            self.assertEqual({t['name'] for t in kb_con.tools_schema()}, expected_consult)
            with self.assertRaises(AtlasError):
                kb_con.call_tool('search', {'query': 'return'})
            self.assertEqual(kb_con.call_tool('table_list', {})['count'], 1)

            kb_full = client_mod.SynapseClient(self.ws, role=role_arg, toolset='full')
            full_names = {t['name'] for t in kb_full.tools_schema()}
            self.assertTrue(expected_consult < full_names)
            self.assertIn('search', full_names)


class S3ConversationalQueryAndMultiAnchorTests(unittest.TestCase):
    """Field-hardened lexical recall: QUERY_STOP isolation and multi-anchor unbiased BM25."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='synapse_s3_anchor_')
        self.root = Path(self.tmp.name)
        self.src = self.root / 'docs'
        self.ws = self.root / 'ws'
        self.idx = self.ws / '_atlas'

        put(
            self.src / 'public' / 'tariffs.md',
            '# Tariffs\n\n'
            '## Zone Nord Standard Plan\n\n'
            'Calls to Nordland with Planet Base cost 17 cents per minute with 19 cents connection fee.\n\n'
            '## Card Topup Channels\n\n'
            'Topup options for prepaid card accounts include mobile app, bank transfer, and retail kiosks.\n',
        )
        # Spurious low-DF hits for an off-vocabulary verb ("pay" -> "paygate") and filler ("fare").
        put(
            self.src / 'public' / 'billing.md',
            '# Billing\n\n'
            '## Paygate Invoice Notice\n\n'
            'Invoices issued by Planet billing can be settled through the Paygate portal.\n\n'
            '## Device Lost FAQ\n\n'
            'Cosa devo fare se ho smarrito il voucher Planet della scheda?\n',
        )
        put(
            self.src / 'public' / 'diagnostics.md',
            '# Diagnostics\n\n'
            '## Error Code E402\n\n'
            'Error E402 indicates a loose optical connector on the Planet gateway unit.\n',
        )
        put(
            self.src / 'Backup' / 'old_tariffs.md',
            '# Archived Tariffs\n\n'
            '## Zone Nord Standard Plan\n\n'
            'Calls to Nordland with Planet Base cost 99 cents per minute (superseded archive).\n',
        )
        put(
            self.src / 'internal' / 'secret_tariffs.md',
            '# Internal Tariffs\n\n'
            '## Zone Nord Internal Override\n\n'
            'Nordland Planet Base internal cost margin 3 cents per minute.\n',
        )
        workspace.init_workspace(self.ws, source=self.src)
        cli.update(self.src, self.idx)
        roles.init_role(
            self.idx, 'customer', preset='external',
            exclude=['internal/**'], author='Alice',
        )

    def tearDown(self):
        self.tmp.cleanup()

    def test_query_stop_strips_conversational_fillers_without_mutating_domain_generic(self):
        from atlas_core import common
        # `QUERY_STOP` must stay decoupled from `STOP` / `DOMAIN_GENERIC` so graph anchors stay invariant.
        self.assertIn('fare', common.QUERY_STOP)
        self.assertIn('posso', common.QUERY_STOP)
        self.assertIn('mia', common.QUERY_STOP)
        self.assertNotIn('fare', common.DOMAIN_GENERIC)
        self.assertNotIn('posso', common.DOMAIN_GENERIC)
        self.assertNotIn('mia', common.DOMAIN_GENERIC)

        # Conversational Italian fillers (including accented "può") are stripped from natural queries.
        self.assertEqual(
            common.query_words('Dove posso fare una ricarica per la mia card?'),
            ['ricarica', 'card'],
        )
        self.assertEqual(common.query_words('Come può sapere lo stato della card?'), ['stato', 'card'])
        # Fallback when a query holds ONLY conversational filler words still produces tokens.
        self.assertTrue(common.query_words('posso fare'))

    def test_multi_anchor_unbiased_bm25_blocks_single_outlier_hijack_and_keeps_rare_codes(self):
        # 1. Off-vocabulary word "pay" matches ONLY "Paygate" (DF=1) in billing.md, while the
        #    remaining 4 terms ("Nordland", "Planet", "Base", "minute") all match public/tariffs.md.
        #    Multi-anchor unbiased BM25 MUST rank live tariffs.md #1 ahead of Paygate and Backup/,
        #    and MUST respect role visibility (never leaking internal/secret_tariffs.md).
        cust = roles.load_role(self.idx, 'customer')
        res = view.find(
            self.idx,
            'Nordland Planet Base: how much do I pay per minute?',
            limit=4,
            as_json=True,
            role=cust,
        )
        paths = [r['fonte'] for r in res['risultati']]
        self.assertTrue(paths)
        self.assertEqual(paths[0], 'public/tariffs.md', paths)
        self.assertFalse(any(p.startswith('internal/') for p in paths), paths)
        # Live tariffs.md strictly precedes Backup/old_tariffs.md (R1 preserved inside multi-anchor!).
        if 'Backup/old_tariffs.md' in paths:
            self.assertLess(paths.index('public/tariffs.md'), paths.index('Backup/old_tariffs.md'))

        # 2. Conversational fillers stripped -> direct conjunctive match on public/tariffs.md,
        #    not hijacked by "fare" in public/billing.md!
        res_it = view.find(
            self.idx,
            'Dove posso fare una topup per la mia prepaid card?',
            limit=3,
            as_json=True,
            role=cust,
        )
        self.assertEqual(res_it['risultati'][0]['fonte'], 'public/tariffs.md')
        self.assertGreaterEqual(res_it['conjunctive_hits'], 1)

        # 3. Genuine rare domain code (E402) STILL wins #1 under unbiased BM25 even when paired
        #    with an off-vocabulary word ("blinking").
        res_code = view.find(
            self.idx,
            'Planet gateway blinking error E402',
            limit=3,
            as_json=True,
            role=cust,
        )
        self.assertEqual(res_code['risultati'][0]['fonte'], 'public/diagnostics.md')


if __name__ == '__main__':
    unittest.main()
