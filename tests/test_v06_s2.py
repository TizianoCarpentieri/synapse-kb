from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest import mock

from atlas_core import cli, graph, index, view
from atlas_core.common import AtlasError
from tests.fixtures import put


def _edge_rows(index_dir: Path, *, live_only_src: bool = False):
    with index.connect(index_dir) as db:
        rows = db.execute(
            'SELECT d.src, d.dst, s1.path src_path, n1.crumbs src_crumbs, n1.start src_start, '
            's2.path dst_path, n2.crumbs dst_crumbs, n2.start dst_start, '
            'd.kind, d.anchor, d.cue, d.score, d.relation, d.origin, d.evidence '
            'FROM dependencies d '
            'JOIN nodes n1 ON n1.id=d.src JOIN sources s1 ON s1.id=n1.sid '
            'JOIN nodes n2 ON n2.id=d.dst JOIN sources s2 ON s2.id=n2.sid '
            'ORDER BY src_path, src_start, dst_path, dst_start, d.kind, d.origin'
        ).fetchall()
    out = []
    for r in rows:
        if live_only_src and r['src_path'].startswith(('Backup/', 'History/', 'tmp/')):
            continue
        ev = json.loads(r['evidence'])
        ev_no_ref = {k: v for k, v in ev.items() if k != 'cue_in'}
        out.append({
            'src_path': r['src_path'],
            'src_crumbs': json.loads(r['src_crumbs']),
            'src_start': r['src_start'],
            'dst_path': r['dst_path'],
            'dst_crumbs': json.loads(r['dst_crumbs']),
            'dst_start': r['dst_start'],
            'kind': r['kind'],
            'anchor': r['anchor'],
            'cue': r['cue'],
            'score': r['score'],
            'relation': r['relation'],
            'origin': r['origin'],
            'evidence_no_ref': ev_no_ref,
            'evidence_raw': r['evidence'],
            'src': r['src'],
            'dst': r['dst'],
        })
    return out


def _edge_signature(rows):
    return [
        (
            r['src_path'], tuple(r['src_crumbs']), r['src_start'],
            r['dst_path'], tuple(r['dst_crumbs']), r['dst_start'],
            r['kind'], r['anchor'], r['cue'], r['score'], r['relation'], r['origin'],
            json.dumps(r['evidence_no_ref'], sort_keys=True, ensure_ascii=False),
        )
        for r in rows
    ]


def _write_parity_corpus(root: Path):
    """Snapshot-free synthetic corpus exercising every graph.py path:
    - lexicographical tie-break between equal-df / equal-weight heading anchors;
    - overlapping multi-word phrases (substring deduplication in distinct_shared);
    - single-word heading anchors (head_df >= 1);
    - volatile path and volatile sentence cues + English/Italian exception cues;
    - markdown links, wikilinks (front matter + body), filename mentions, unique headings,
      and reverse qualifying reference edges.
    """
    put(
        root / 'manuals/vega.md',
        '# Vega manual\n\n'
        '## Cobalt valve assembly\n\n'
        'The cobalt valve assembly requires dry storage and annual pressure calibration. '
        'Standard titanium gasket seals last twenty-four months under normal load.\n\n'
        '## Zebra anchor alpha anchor\n\n'
        'Notice that zebra anchor and alpha anchor share identical frequency across documents. '
        'Both phrases define the baseline inspection checklist for field technicians.\n\n'
        '## Quartzometer protocol\n\n'
        'The quartzometer device must be zeroed prior to every measurement shift.\n',
    )
    put(
        root / 'manuals/lyra.md',
        '# Lyra manual\n\n'
        '## Lyra return window\n\n'
        'The Lyra return window is thirty calendar days from verified delivery with original seal.\n\n'
        '## Cobalt valve maintenance\n\n'
        'Inspect the cobalt valve housing before replacing the titanium gasket cartridge.\n',
    )
    put(
        root / 'manuals/orion.md',
        '# Orion manual\n\n'
        '## Thermal shielding\n\n'
        'Ceramic liners prevent heat transfer across bulkheads during sustained operation.\n\n'
        '## Acoustic baffles\n\n'
        'Foam inserts dampen turbine resonance in enclosed machinery rooms.\n\n'
        '## Optical couplers\n\n'
        'Fiber ferrules must be cleaned with anhydrous isopropyl swabs before mating.\n\n'
        '## Hydraulic accumulators\n\n'
        'Nitrogen pre-charge pressure must be checked at ambient shop temperature.\n\n'
        '## Pneumatic manifolds\n\n'
        'Quick-connect fittings require brass dust caps whenever hoses are detached.\n\n'
        '## Grounding straps\n\n'
        'Braided copper leads bond chassis panels to the primary earth busbar.\n',
    )
    put(
        root / 'manuals/cygnus.md',
        '# Cygnus manual\n\n'
        '## Bearing lubrication\n\n'
        'Synthetic grease cartridges are injected at every five hundred operating hours.\n\n'
        '## Coolant filtration\n\n'
        'Micron strainers trap metallic particulates upstream of the heat exchanger.\n\n'
        '## Relay cabinets\n\n'
        'Din-rail contactors must maintain twenty millimeters of lateral clearance.\n\n'
        '## Exhaust louvers\n\n'
        'Motorized dampers close automatically whenever intake airflow drops to zero.\n\n'
        '## Pressure gauges\n\n'
        'Glycerin-filled dials dampen needle flutter on high-vibration pump skids.\n\n'
        '## Cable trays\n\n'
        'Shielded instrumentation harnesses travel separately from three-phase feeders.\n',
    )
    put(
        root / 'updates/volatile_notes.md',
        '---\n'
        'related: [[lyra]]\n'
        '---\n\n'
        '# Field bulletin\n\n'
        '## Cobalt valve assembly exception\n\n'
        'Except for marine units, the cobalt valve assembly uses stainless retainers instead of brass. '
        'Titanium gasket kits must be swapped every six months on coastal rigs.\n\n'
        '## Tie break bulletin\n\n'
        'Warning: zebra anchor and alpha anchor both require dual sign-off during winter audits.\n\n'
        '## Quartzometer override\n\n'
        'Salvo diversa autorizzazione scritta, lo strumento quartzometer richiede calibrazione trimestrale.\n\n'
        '## Cross references\n\n'
        'Notwithstanding the Lyra return window, demonstration units are excluded from refunds. '
        'See [the Orion manual](../manuals/orion.md) and check lyra.md or [[vega]] for general procedures.\n',
    )


class S2ParityAndSnapshotInvarianceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='synapse_s2_'))
        self.src = self.tmp / 'docs'
        self.idx = self.tmp / 'index'

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_a_snapshot_free_parity_tiebreak_and_spill_equivalence(self):
        _write_parity_corpus(self.src)
        index.build(self.src, output=self.idx)

        # 1. In-memory path (default for small corpora)
        stats_mem = graph.build_dependencies(self.idx)
        rows_mem = _edge_rows(self.idx)
        self.assertTrue(rows_mem)

        # Policy version bumped to v4
        with index.connect(self.idx) as db:
            self.assertTrue(index.meta(db, 'graph_policy_version', '').startswith('4:'))
            # Verify ref_of matches index.reference(db, nid) on every emitted edge
            for r in rows_mem:
                ev = json.loads(r['evidence_raw'])
                self.assertIn(ev['cue_in'], (index.reference(db, r['src']), index.reference(db, r['dst'])))

        # Lexicographical tie-break: "zebra anchor" appears BEFORE "alpha anchor" in source text,
        # so naive insertion-order int IDs would have picked "zebra anchor" on equal weight.
        # Exact v3 parity MUST pick "alpha anchor" lexicographically!
        tie_edges = [
            r for r in rows_mem
            if r['origin'] == 'heuristic'
            and r['src_crumbs'] == ['Vega manual', 'Zebra anchor alpha anchor']
            and r['dst_crumbs'] == ['Field bulletin', 'Tie break bulletin']
        ]
        self.assertTrue(tie_edges, 'Expected heuristic tie-break edge')
        self.assertEqual(tie_edges[0]['anchor'], 'alpha anchor')

        # Single-word heading anchor ("quartzometer") + Italian exception cue works
        single_edges = [
            r for r in rows_mem
            if r['origin'] == 'heuristic'
            and r['src_crumbs'] == ['Vega manual', 'Quartzometer protocol']
            and r['dst_crumbs'] == ['Field bulletin', 'Quartzometer override']
        ]
        self.assertTrue(single_edges, 'Expected single-word heading anchor edge')
        self.assertEqual(single_edges[0]['anchor'], 'quartzometer')

        # Overlapping phrase dedup ("cobalt valve assembly" vs "cobalt valve") + second distinct anchor ("titanium gasket")
        cobalt_edges = [
            r for r in rows_mem
            if r['origin'] == 'heuristic'
            and r['src_crumbs'] == ['Vega manual', 'Cobalt valve assembly']
            and r['dst_crumbs'] == ['Field bulletin', 'Cobalt valve assembly exception']
        ]
        self.assertTrue(cobalt_edges)
        self.assertEqual(cobalt_edges[0]['anchor'], 'cobalt valve assembly')

        # Explicit references: front-matter wikilink, body wikilink, markdown link, filename, unique heading, reverse exception
        ref_origins = {(r['src_path'], r['dst_path'], r['kind'], r['evidence_no_ref'].get('resolved_by')) for r in rows_mem if r['origin'] == 'reference'}
        self.assertIn(('updates/volatile_notes.md', 'manuals/lyra.md', 'riferimento_esplicito', 'front matter link'), ref_origins)
        self.assertIn(('updates/volatile_notes.md', 'manuals/lyra.md', 'riferimento_esplicito', 'unique heading title'), ref_origins)
        self.assertIn(('updates/volatile_notes.md', 'manuals/lyra.md', 'riferimento_esplicito', 'file name'), ref_origins)
        self.assertIn(('updates/volatile_notes.md', 'manuals/vega.md', 'riferimento_esplicito', 'wikilink'), ref_origins)
        self.assertIn(('updates/volatile_notes.md', 'manuals/orion.md', 'riferimento_esplicito', 'markdown link'), ref_origins)
        self.assertIn(('manuals/lyra.md', 'updates/volatile_notes.md', 'eccezione_deroga', None), ref_origins)

        # 2. Forced Bloom + spill path produces 100% bit-for-bit identical rows (including evidence & scores)
        with mock.patch.object(graph, '_SPILL_THRESHOLD', 0):
            stats_spill = graph.build_dependencies(self.idx)
            rows_spill = _edge_rows(self.idx)

        self.assertEqual(stats_spill['valid_anchors'], stats_mem['valid_anchors'])
        self.assertEqual(stats_spill['edges_total'], stats_mem['edges_total'])
        self.assertEqual(stats_spill['edges_from_explicit_references'], stats_mem['edges_from_explicit_references'])
        self.assertEqual(rows_spill, rows_mem)

        # 3. Verify 100% exact parity against the pinned Policy v3 edge set (all 13 edges)
        expected_v3_edges = [
            ('manuals/lyra.md', 'Lyra return window', 'updates/volatile_notes.md', 'Cross references', 'eccezione_deroga', 'lyra return window', 55.0, 'reference'),
            ('manuals/lyra.md', 'Cobalt valve maintenance', 'manuals/vega.md', 'Cobalt valve assembly', 'prerequisito_vincolo', 'cobalt valve', 22.151, 'heuristic'),
            ('manuals/lyra.md', 'Cobalt valve maintenance', 'updates/volatile_notes.md', 'Cobalt valve assembly exception', 'eccezione_deroga', 'cobalt valve', 19.776, 'heuristic'),
            ('manuals/vega.md', 'Cobalt valve assembly', 'updates/volatile_notes.md', 'Cobalt valve assembly exception', 'eccezione_deroga', 'cobalt valve assembly', 23.923, 'heuristic'),
            ('manuals/vega.md', 'Zebra anchor alpha anchor', 'updates/volatile_notes.md', 'Tie break bulletin', 'appunto_volatile', 'alpha anchor', 21.927, 'heuristic'),
            ('manuals/vega.md', 'Zebra anchor alpha anchor', 'updates/volatile_notes.md', 'Cross references', 'appunto_volatile', 'vega', 10.035, 'heuristic'),
            ('manuals/vega.md', 'Quartzometer protocol', 'updates/volatile_notes.md', 'Quartzometer override', 'eccezione_deroga', 'quartzometer', 9.782, 'heuristic'),
            ('updates/volatile_notes.md', '', 'manuals/lyra.md', 'Lyra manual', 'riferimento_esplicito', 'lyra', 30.0, 'reference'),
            ('updates/volatile_notes.md', 'Cobalt valve assembly exception', 'manuals/vega.md', 'Cobalt valve assembly', 'prerequisito_vincolo', 'cobalt valve assembly', 22.151, 'heuristic'),
            ('updates/volatile_notes.md', 'Cross references', 'manuals/lyra.md', 'Lyra manual', 'riferimento_esplicito', 'lyra.md', 60.0, 'reference'),
            ('updates/volatile_notes.md', 'Cross references', 'manuals/lyra.md', 'Lyra return window', 'riferimento_esplicito', 'lyra return window', 60.0, 'reference'),
            ('updates/volatile_notes.md', 'Cross references', 'manuals/orion.md', 'Orion manual', 'riferimento_esplicito', 'manuals/orion.md', 60.0, 'reference'),
            ('updates/volatile_notes.md', 'Cross references', 'manuals/vega.md', 'Vega manual', 'riferimento_esplicito', 'vega', 60.0, 'reference'),
        ]
        actual_tuples = [
            (
                r['src_path'],
                r['src_crumbs'][-1] if r['src_crumbs'] else '',
                r['dst_path'],
                r['dst_crumbs'][-1] if r['dst_crumbs'] else '',
                r['kind'],
                r['anchor'],
                r['score'],
                r['origin'],
            )
            for r in rows_mem
        ]
        self.assertEqual(stats_mem['valid_anchors'], 27)
        self.assertEqual(actual_tuples, expected_v3_edges)

    def test_b_snapshot_copies_do_not_perturb_df_or_live_edges(self):
        _write_parity_corpus(self.src)
        res_before = cli.update(self.src, self.idx)
        live_edges_before = _edge_signature(_edge_rows(self.idx, live_only_src=True))
        valid_anchors_before = res_before['dependencies']['valid_anchors']
        self.assertTrue(live_edges_before)

        # Add full copies of EVERY live file into Backup/ (multiple copies to stress df, n_live,
        # filename collisions, unique-heading collisions, wikilink Resolver collisions, and
        # reverse exception-edge injection onto live documents) plus an archived file citing live vega.md.
        vega_text = (self.src / 'manuals/vega.md').read_text(encoding='utf-8')
        lyra_text = (self.src / 'manuals/lyra.md').read_text(encoding='utf-8')
        notes_text = (self.src / 'updates/volatile_notes.md').read_text(encoding='utf-8')

        put(self.src / 'Backup/vega.md', vega_text)
        put(self.src / 'Backup/lyra.md', lyra_text)
        put(self.src / 'Backup/volatile_notes.md', notes_text)
        for i in range(6):
            put(self.src / f'Backup/snap_{i}/vega.md', vega_text)
            put(self.src / f'Backup/snap_{i}/volatile_notes.md', notes_text)
        put(
            self.src / 'Backup/archived_pointer.md',
            '# Archived pointer\n\nSee [the current Vega manual](../manuals/vega.md) for active rules.\n',
        )

        res_after = cli.update(self.src, self.idx)
        all_edges_after = _edge_rows(self.idx)
        live_edges_after = _edge_signature(_edge_rows(self.idx, live_only_src=True))

        # 1. Heuristic df / head_df / n_live completely unperturbed
        self.assertEqual(res_after['dependencies']['valid_anchors'], valid_anchors_before)

        # 2. Every single outgoing edge from live documents (heuristic AND explicit reference,
        #    every score/anchor/dst/evidence) is 100% invariant!
        self.assertEqual(live_edges_after, live_edges_before)

        # 3. Zero heuristic edges touch any snapshot document
        snap_heur = [
            r for r in all_edges_after
            if r['origin'] == 'heuristic'
            and (r['src_path'].startswith('Backup/') or r['dst_path'].startswith('Backup/'))
        ]
        self.assertEqual(snap_heur, [])

        # 4. Zero reverse reference edges injected from Backup/ onto live documents
        live_to_snap = [
            r for r in all_edges_after
            if not r['src_path'].startswith('Backup/') and r['dst_path'].startswith('Backup/')
        ]
        self.assertEqual(live_to_snap, [])

        # 5. Forward explicit link FROM snapshot TO live document is preserved
        self.assertTrue(any(
            r['src_path'] == 'Backup/archived_pointer.md'
            and r['dst_path'] == 'manuals/vega.md'
            and r['origin'] == 'reference'
            for r in all_edges_after
        ))

    def test_snapshot_only_corpus_builds_explicit_references_cleanly(self):
        put(self.src / 'Backup/a.md', '# Archive A\n\nSee [Archive B](b.md) for legacy details.\n')
        put(self.src / 'Backup/b.md', '# Archive B\n\nLegacy storage specification.\n')
        index.build(self.src, output=self.idx)
        stats = graph.build_dependencies(self.idx)
        self.assertEqual(stats['valid_anchors'], 0)
        self.assertEqual(stats['edges_from_explicit_references'], 1)


class S2SequentialIoVerifyAndMigrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='synapse_s2_io_'))
        self.src = self.tmp / 'docs'
        self.idx = self.tmp / 'index'

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_single_cache_open_per_sid_and_checksum_integrity(self):
        # Create 4 documents, each with 8 distinct sections so total passages >> total sources.
        for doc_i in range(4):
            sections = [f'# Manual {doc_i}\n']
            for sec_i in range(8):
                sections.append(
                    f'## Module {doc_i} subsystem {sec_i}\n\n'
                    f'The module {doc_i} subsystem {sec_i} requires calibration check every quarter. '
                    f'Except for cold-weather deployments, standard gaskets apply.\n'
                )
            put(self.src / f'manuals/doc_{doc_i}.md', '\n'.join(sections))
        index.build(self.src, output=self.idx)

        with index.connect(self.idx) as db:
            n_passages = db.execute("SELECT COUNT(*) FROM nodes WHERE kind='passage'").fetchone()[0]
            n_sources = db.execute('SELECT COUNT(*) FROM sources').fetchone()[0]
        self.assertGreaterEqual(n_passages, 24)
        self.assertEqual(n_sources, 4)

        cache_dir = (self.idx / 'testi').resolve()
        opened_caches: list[str] = []
        real_open = Path.open

        def counting_open(path_self, *args, **kwargs):
            try:
                resolved = path_self.resolve()
                if resolved.is_relative_to(cache_dir):
                    opened_caches.append(resolved.name)
            except OSError:
                pass
            return real_open(path_self, *args, **kwargs)

        with mock.patch.object(Path, 'open', counting_open):
            graph.build_dependencies(self.idx)

        # Every cache file opened ONCE per sid (4 opens total, NOT 32+ per passage!)
        self.assertEqual(len(opened_caches), n_sources)
        self.assertEqual(len(set(opened_caches)), n_sources)

        # Tampering a byte in derived cache text is still detected in-memory via checksum
        first_cache = sorted(cache_dir.glob('*.txt'))[0]
        original = first_cache.read_bytes()
        tampered = bytes([original[0] ^ 0x20]) + original[1:]
        first_cache.write_bytes(tampered)
        with self.assertRaises(AtlasError):
            graph.build_dependencies(self.idx)

    def test_verify_default_false_and_verifica_propagation(self):
        put(self.src / 'manuals/alpha.md', '# Alpha guide\n\n## Thermal limit\n\nMaximum load is 40 degrees.\n')
        put(self.src / 'updates/notice.md', '# Update\n\n## Thermal limit exception\n\nExcept for outdoor racks, thermal limit is 40 degrees.\n')
        cli.update(self.src, self.idx)

        # Default build_dependencies(verify=False) must NOT re-hash unchanged sources
        with mock.patch.object(view, 'sha_file', wraps=view.sha_file) as sha_spy:
            graph.build_dependencies(self.idx)
            self.assertEqual(sha_spy.call_count, 0)

        # Explicit verify=True DOES re-hash every source
        with mock.patch.object(view, 'sha_file', wraps=view.sha_file) as sha_spy:
            graph.build_dependencies(self.idx, verify=True)
            self.assertEqual(sha_spy.call_count, 2)

        # Same-size, same-mtime tampering on disk:
        target = self.src / 'manuals/alpha.md'
        st = target.stat()
        old_bytes = target.read_bytes()
        new_bytes = old_bytes.replace(b'40 degrees', b'90 degrees')
        self.assertEqual(len(new_bytes), len(old_bytes))
        target.write_bytes(new_bytes)
        os.utime(target, ns=(st.st_atime_ns, st.st_mtime_ns))

        # Without --verifica: trusts matching stat metadata in build_dependencies
        graph.build_dependencies(self.idx, verify=False)

        # With verify=True: catches same-stat tampering!
        with self.assertRaises(AtlasError):
            graph.build_dependencies(self.idx, verify=True)

        # CLI `graph --rebuild` propagates verify=False by default and verify=True for --verifica / --verify
        target.write_bytes(old_bytes)
        os.utime(target, ns=(st.st_atime_ns, st.st_mtime_ns))
        with mock.patch.object(graph, 'build_dependencies', wraps=graph.build_dependencies) as dep_spy:
            args_no_ver = cli.parser().parse_args(['graph', '--rebuild', '--index', str(self.idx)])
            cli.dispatch(args_no_ver, self.idx)
            self.assertFalse(dep_spy.call_args.kwargs.get('verify'))

            for flag in ('--verifica', '--verify'):
                args_ver = cli.parser().parse_args(['graph', '--rebuild', flag, '--index', str(self.idx)])
                cli.dispatch(args_ver, self.idx)
                self.assertTrue(dep_spy.call_args.kwargs.get('verify'))

        # On tampered source, `graph --rebuild --verifica` fails inside build_dependencies before export_graph
        target.write_bytes(new_bytes)
        os.utime(target, ns=(st.st_atime_ns, st.st_mtime_ns))
        with mock.patch('atlas_core.visuals.export_graph') as exp_mock:
            args_ver = cli.parser().parse_args(['graph', '--rebuild', '--verifica', '--index', str(self.idx)])
            with self.assertRaises(AtlasError):
                cli.dispatch(args_ver, self.idx)
            self.assertEqual(exp_mock.call_count, 0)

        # `cli.update(..., verify=True)` propagates verify=True to build_dependencies as well
        with mock.patch.object(graph, 'build_dependencies', wraps=graph.build_dependencies) as dep_spy:
            target.write_bytes(old_bytes)
            os.utime(target, ns=(st.st_atime_ns, st.st_mtime_ns))
            cli.update(self.src, self.idx, verify=True, force=True)
            self.assertTrue(dep_spy.called)
            self.assertTrue(dep_spy.call_args.kwargs.get('verify'))

    def test_v05_policy_v3_triggers_in_place_graph_rebuild_without_reextraction(self):
        put(self.src / 'manuals/alpha.md', '# Alpha guide\n\n## Thermal limit\n\nMaximum load is 40 degrees.\n')
        put(self.src / 'updates/notice.md', '# Update\n\n## Thermal limit exception\n\nExcept for outdoor racks, thermal limit is 40 degrees.\n')
        cli.update(self.src, self.idx)

        # Simulate a v0.5 index stamped with Policy v3
        with index.connect(self.idx, write=True) as db:
            db.execute('BEGIN IMMEDIATE')
            index.set_meta(db, 'graph_policy_version', '3:' + json.dumps(list(index.snapshot_folders(db))))
            db.commit()

        res = cli.update(self.src, self.idx)
        self.assertFalse(res['prose_changed'])
        self.assertEqual(res['aggiornati'], 0)
        self.assertEqual(res['nuovi'], 0)
        self.assertNotIn('skipped', res['dependencies'])
        with index.connect(self.idx) as db:
            self.assertTrue(index.meta(db, 'graph_policy_version', '').startswith('4:'))

    def test_benchmark_peak_rss_mib_returns_positive_float(self):
        import importlib.util

        bench_path = Path(__file__).resolve().parents[1] / 'scripts' / 'benchmark.py'
        spec = importlib.util.spec_from_file_location('synapse_benchmark_mod', bench_path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        rss = mod.peak_rss_mib()
        self.assertIsInstance(rss, float)
        self.assertGreater(rss, 0.0)


if __name__ == '__main__':
    unittest.main()
