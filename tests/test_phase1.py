"""Phase 1 tests: streaming tabular engine, document hygiene, and universal outside_filter."""
from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from zipfile import ZipFile

from atlas_core import cli, consult, graph, index, mcp_server, memory, overview, tables, view, workspace


def _make_large_xlsx(path: Path, n_rows: int = 230, date1904: bool = False):
    """Build a valid minimal stdlib XLSX with a 2-row banner, sparse columns and Excel serial dates."""
    # Serial 45658 in 1900 epoch = 2025-01-01 (1899-12-30 + 45658 days)
    # Serial 44196 in 1904 epoch = 2025-01-01 (1904-01-01 + 44196 days)
    base_serial = 44196 if date1904 else 45658
    shared = ['Quarterly Report', 'Generated automatically', 'item_code', 'category', 'amount', 'record_date', 'ALPHA', 'BETA']
    ss_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        + ''.join(f'<si><t>{s}</t></si>' for s in shared)
        + '</sst>'
    )
    styles_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<numFmts count="1"><numFmt numFmtId="164" formatCode="yyyy-mm-dd"/></numFmts>'
        '<cellXfs count="3">'
        '<xf numFmtId="0"/>'
        '<xf numFmtId="14"/>'
        '<xf numFmtId="164"/>'
        '</cellXfs>'
        '</styleSheet>'
    )
    rows = [
        '<row r="1"><c r="A1" t="s"><v>0</v></c></row>',
        '<row r="2"><c r="A2" t="s"><v>1</v></c></row>',
        '<row r="3">'
        '<c r="A3" t="s"><v>2</v></c>'
        '<c r="B3" t="s"><v>3</v></c>'
        '<c r="D3" t="s"><v>4</v></c>'
        '<c r="E3" t="s"><v>5</v></c>'
        '</row>',
    ]
    for i in range(n_rows):
        r = i + 4
        code = f'00{i:04d}'  # leading zeros must stay text!
        cat_idx = 6 if i % 2 == 0 else 7
        amt = 'N/D' if i == 5 else f'{10.5 + i:.2f}'
        amt_cell = f'<c r="D{r}" t="inlineStr"><is><t>{amt}</t></is></c>' if amt == 'N/D' else f'<c r="D{r}"><v>{amt}</v></c>'
        serial = base_serial + (i % 30)
        style_id = 1 if i % 2 == 0 else 2
        rows.append(
            f'<row r="{r}">'
            f'<c r="A{r}" t="inlineStr"><is><t>{code}</t></is></c>'
            f'<c r="B{r}" t="s"><v>{cat_idx}</v></c>'
            f'{amt_cell}'
            f'<c r="E{r}" s="{style_id}"><v>{serial}</v></c>'
            f'</row>'
        )
    sheet_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>'
        + ''.join(rows)
        + '</sheetData></worksheet>'
    )
    wb_pr = '<workbookPr date1904="1"/>' if date1904 else '<workbookPr/>'
    wb_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        f'{wb_pr}<sheets><sheet name="Ledger" sheetId="1" r:id="rId1"/></sheets></workbook>'
    )
    rels_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
        '</Relationships>'
    )
    with ZipFile(path, 'w') as z:
        z.writestr('xl/workbook.xml', wb_xml)
        z.writestr('xl/_rels/workbook.xml.rels', rels_xml)
        z.writestr('xl/sharedStrings.xml', ss_xml)
        z.writestr('xl/styles.xml', styles_xml)
        z.writestr('xl/worksheets/sheet1.xml', sheet_xml)


def _make_simple_pdf(path: Path, pages_text: list[str]):
    """Write a valid minimal text-bearing PDF without external writers."""
    objs = []

    def add(body: str) -> int:
        objs.append(body)
        return len(objs)

    font_id = add('<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>')
    page_ids = []
    for text in pages_text:
        lines = [ln.replace('\\', '\\\\').replace('(', '\\(').replace(')', '\\)') for ln in text.splitlines()]
        ops = ['BT', '/F1 10 Tf', '40 760 Td', '12 TL']
        for idx, ln in enumerate(lines):
            ops.append(f'({ln}) Tj' if idx == 0 else f'T* ({ln}) Tj')
        ops.append('ET')
        stream = '\n'.join(ops).encode('latin-1', errors='replace')
        c_id = add(f'<< /Length {len(stream)} >>\nstream\n{stream.decode("latin-1")}\nendstream')
        page_ids.append((c_id,))

    pages_id = len(objs) + len(page_ids) + 1
    p_refs = []
    for (c_id,) in page_ids:
        pid = add(f'<< /Type /Page /Parent {pages_id} 0 R /MediaBox [0 0 612 792] '
                  f'/Resources << /Font << /F1 {font_id} 0 R >> >> /Contents {c_id} 0 R >>')
        p_refs.append(f'{pid} 0 R')
    add(f'<< /Type /Pages /Kids [{" ".join(p_refs)}] /Count {len(p_refs)} >>')
    catalog_id = add(f'<< /Type /Catalog /Pages {pages_id} 0 R >>')

    out = bytearray(b'%PDF-1.4\n')
    offsets = [0]
    for idx, body in enumerate(objs, 1):
        offsets.append(len(out))
        out.extend(f'{idx} 0 obj\n{body}\nendobj\n'.encode('latin-1'))
    xref_pos = len(out)
    out.extend(f'xref\n0 {len(objs) + 1}\n0000000000 65535 f \n'.encode('latin-1'))
    for off in offsets[1:]:
        out.extend(f'{off:010d} 00000 n \n'.encode('latin-1'))
    out.extend(f'trailer\n<< /Size {len(objs) + 1} /Root {catalog_id} 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n'.encode('latin-1'))
    path.write_bytes(bytes(out))


class TabularEngineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.docs = self.base / 'docs'
        self.ws = self.base / 'ws'
        (self.docs / 'catalog').mkdir(parents=True)
        (self.docs / 'guides').mkdir(parents=True)

        # Large CSV (600 rows): 590 COMMON widgets + 10 RARE widgets at the very end to test zero top-K false negatives
        rows = ['sku,name,department,brand,price_eur,region_code']
        for i in range(600):
            sku = f'00{i:05d}'  # leading zeros must stay text!
            dept = 'RARE' if i >= 590 else 'COMMON'
            brand = 'Zenith' if i >= 590 else 'Acme'
            price = 'N/D' if i == 3 else f'{5.0 + (i % 50) * 1.5:.2f}'
            rc = 'R2' if i >= 590 else 'R1'
            rows.append(f'{sku},Industrial widget model {i},{dept},{brand},{price},{rc}')
        (self.docs / 'catalog' / 'items.csv').write_text('\n'.join(rows) + '\n', encoding='utf-8')

        # Small relational sibling CSV (3 rows) sharing region_code -> auto-promoted to tabular!
        (self.docs / 'catalog' / 'regions.csv').write_text(
            'region_code,region_name,zone\nR1,North Region,EU-N\nR2,South Region,EU-S\nR3,West Region,EU-W\n',
            encoding='utf-8',
        )

        # Standalone small CSV (< 200 rows, no shared column) -> stays prose!
        (self.docs / 'guides' / 'hours.csv').write_text(
            'day,open_time\nMonday,09:00\nTuesday,09:00\n', encoding='utf-8',
        )

        # Prose guide referencing the catalog topic
        (self.docs / 'guides' / 'policy.md').write_text(
            '# Widget Warranty Policy\n\nIndustrial widget units include a two-year standard warranty.\n',
            encoding='utf-8',
        )

        workspace.init_workspace(self.ws, source=self.docs)
        self.idx = self.ws / '_atlas'
        self.build_res = cli.update(self.docs, self.idx)

    def tearDown(self):
        self.tmp.cleanup()

    def test_routing_completeness_and_leading_zeros(self):
        self.assertEqual(self.build_res['tabular_sources'], 2)
        listed = tables.list_tables(self.idx)
        names = {t['name'] for t in listed['tables']}
        self.assertEqual(names, {'items', 'regions'})

        # Completeness treats tabular sources as extracted, not not_extracted
        ov = overview.summary(self.idx, as_json=True)
        self.assertEqual(ov['completeness']['not_extracted'], [])
        self.assertTrue(ov['completeness']['complete'])
        self.assertEqual(len(ov['completeness']['tabular_sources']), 2)
        self.assertTrue(len(ov['tables']) == 2)
        self.assertIn('## Tables', (self.idx / 'panorama.md').read_text(encoding='utf-8'))

        # Leading zeros preserved verbatim & non_numeric_rows disclosed
        schema = tables.table_schema(self.idx, 'items')
        cols = {c['col_name']: c for c in schema['columns']}
        self.assertEqual(cols['sku']['type'], 'text')
        self.assertTrue(cols['sku']['is_key_candidate'])
        self.assertEqual(cols['price_eur']['type'], 'real')
        self.assertEqual(cols['price_eur']['non_numeric_rows'], 1)
        self.assertEqual(cols['price_eur']['min'], '5.0')

        # Standalone small CSV remained prose
        rep = view.report(self.idx)
        by_path = {s['path']: s['status'] for s in rep['fonti']}
        self.assertEqual(by_path['guides/hours.csv'], 'ok')
        self.assertEqual(by_path['catalog/items.csv'], 'tabular')
        self.assertEqual(by_path['catalog/regions.csv'], 'tabular')

    def test_filter_aware_fts_zero_topk_false_negatives_and_joins(self):
        # 590 COMMON rows come before the 10 RARE rows: filter-aware FTS must find ALL 10 RARE rows
        q = tables.query_table(self.idx, 'items', text='widget', where=['department=rare'], limit=20)
        self.assertEqual(q['returned'], 10)
        self.assertTrue(all(r['department'] == 'RARE' for r in q['rows']))
        self.assertEqual(q['rows'][0]['sku'], '0000590')

        # Strict --exact rejects wrong case
        q_exact = tables.query_table(self.idx, 'items', text='widget', where=['department=rare'], exact=True)
        self.assertEqual(q_exact['returned'], 0)

        # Candidate join detected automatically & usable in query + count (including relevance + group-by!)
        j_q = tables.query_table(self.idx, 'items', text='widget', joins=['regions'],
                                 where=['regions.zone=EU-S'], sort='price_eur:asc', limit=10)
        self.assertEqual(j_q['returned'], 10)
        self.assertEqual(j_q['rows'][0]['region_name'], 'South Region')
        j_rel = tables.query_table(self.idx, 'items', text='widget', joins=['regions'],
                                   group_by='items.sku', sort='relevance', limit=5)
        self.assertEqual(j_rel['returned'], 5)

        cnt = tables.count_table(self.idx, 'items', where=['department=COMMON'], stats='price_eur', by='region_code')
        self.assertEqual(cnt['count'], 590)
        self.assertEqual(cnt['stats']['null_or_unparseable_in_result'], 1)
        self.assertEqual(cnt['stats']['min'], 5.0)

    def test_tabular_outside_filter_excludes_high_cardinality_keys(self):
        # No Zenith items in COMMON, but 10 exist in RARE -> outside_filter reports RARE (categorical <= 500)
        res = tables.query_table(self.idx, 'items', text='Zenith', where=['department=COMMON'])
        self.assertEqual(res['returned'], 0)
        self.assertIsNotNone(res['outside_filter'])
        self.assertEqual(res['outside_filter']['in_filter'], 0)
        self.assertEqual(res['outside_filter']['elsewhere_allowed'], 10)
        self.assertEqual(res['outside_filter']['top_locations'][0]['column'], 'department')
        self.assertEqual(res['outside_filter']['top_locations'][0]['values'][0], {'value': 'RARE', 'count': 10})

        # Multiple filters: removing user filters reports all 600 widget matches and both categorical breakdowns
        res_multi = tables.query_table(self.idx, 'items', text='widget', where=['department=COMMON', 'brand=Zenith'])
        self.assertEqual(res_multi['returned'], 0)
        self.assertEqual(res_multi['outside_filter']['elsewhere_allowed'], 600)
        self.assertEqual({loc['column'] for loc in res_multi['outside_filter']['top_locations']}, {'department', 'brand'})

        # Filtering on high-cardinality key `sku` must NOT dump SKU values in top_locations
        res_key = tables.query_table(self.idx, 'items', text='widget', where=['sku=9999999'])
        self.assertIsNotNone(res_key['outside_filter'])
        self.assertEqual(res_key['outside_filter']['elsewhere_allowed'], 600)
        self.assertEqual(res_key['outside_filter']['top_locations'], [])

    def test_federated_consult_read_preview_and_mcp_tools(self):
        self.assertFalse(tables.probe(self.idx, 'industrial unrelated procedure'))
        partial = tables.probe(self.idx, 'industrial unrelated widget')
        self.assertEqual(partial[0]['match_mode'], 'matching_terms: industrial widget')
        self.assertTrue(partial[0]['sample_rows'])
        c = consult.consult(self.idx, 'industrial widget', as_json=True)
        self.assertTrue(c['passages'])
        self.assertTrue(c['tabular_matches'])
        self.assertEqual(c['tabular_matches'][0]['table'], 'items')

        # `read` on tabular path returns schema + sample preview, not error
        preview = view.read(self.idx, ['catalog/items.csv'], as_json=True)
        self.assertEqual(preview[0]['kind'], 'tabular')
        self.assertEqual(len(preview[0]['sample_rows']), 10)

        # MCP tools parity
        srv = mcp_server.Server(self.idx, self.ws)
        tool_names = {t['name'] for t in srv.call('tools/list', {})['tools']}
        self.assertTrue({'table_list', 'table_schema', 'table_query', 'table_count'} <= tool_names)
        r_list = srv.tool('table_list', {})
        self.assertFalse(r_list['isError'])
        self.assertEqual(r_list['structuredContent']['count'], 2)
        r_q = srv.tool('table_query', {'table': 'items', 'query': 'widget', 'where': ['department=RARE']})
        self.assertFalse(r_q['isError'])
        self.assertEqual(r_q['structuredContent']['returned'], 10)

    def test_incremental_update_skips_prose_graph_on_tabular_only_change(self):
        p = self.docs / 'catalog' / 'items.csv'
        p.write_text(p.read_text(encoding='utf-8') + '0000600,Industrial widget model 600,RARE,Zenith,99.00,R2\n', encoding='utf-8')
        upd = cli.update(self.docs, self.idx)
        self.assertTrue(upd['dependencies'].get('skipped'))
        self.assertEqual(tables.count_table(self.idx, 'items')['count'], 601)

    def test_content_addressed_table_row_anchor_lifecycle(self):
        added = memory.add_note(self.idx, 'Check Zenith pricing before quoting.', 'Zenith SKU note',
                                sources=['table:items#sku=0000590'], author='Alice')
        nid = added['note_id']
        n = memory.notes(self.idx, nid)[0]
        self.assertEqual(n['bindings'][0]['state'], 'exact')

        # Edit an UNRELATED row -> anchor automatically relocates (`relocated`)
        p = self.docs / 'catalog' / 'items.csv'
        text = p.read_text(encoding='utf-8')
        p.write_text(text.replace('0000001,Industrial widget model 1', '0000001,Industrial widget updated 1'), encoding='utf-8')
        cli.update(self.docs, self.idx)
        n = memory.notes(self.idx, nid)[0]
        self.assertEqual(n['bindings'][0]['state'], 'relocated')
        self.assertEqual(n['stale_bindings'], 0)

        # Edit the ANCHORED row's price -> `drifted` with col:price_eur flag
        text = p.read_text(encoding='utf-8')
        p.write_text(text.replace('0000590,Industrial widget model 590,RARE,Zenith,65.00,R2',
                                  '0000590,Industrial widget model 590,RARE,Zenith,79.00,R2'), encoding='utf-8')
        cli.update(self.docs, self.idx)
        n = memory.notes(self.idx, nid)[0]
        self.assertEqual(n['bindings'][0]['state'], 'drifted')
        self.assertIn('col:price_eur', n['bindings'][0]['flags'])

        # Person accepts rebind -> exact again and history preserved
        memory.accept_rebind(self.idx, nid, author='Alice')
        n = memory.notes(self.idx, nid)[0]
        self.assertEqual(n['bindings'][0]['state'], 'exact')
        self.assertTrue(n['explicit_refs']['sources'][0].get('history'))

        # Delete anchored row -> stale (`row_deleted`)
        lines = [ln for ln in p.read_text(encoding='utf-8').splitlines() if not ln.startswith('0000590,')]
        p.write_text('\n'.join(lines) + '\n', encoding='utf-8')
        cli.update(self.docs, self.idx)
        n = memory.notes(self.idx, nid)[0]
        self.assertEqual(n['bindings'][0]['state'], 'stale')
        self.assertIn('row_deleted', n['bindings'][0]['flags'])

    def test_many_to_many_count_refused(self):
        # Two tables sharing a non-unique column -> many_to_many
        a_rows = ['tag_code,a_val'] + [f'T{i % 10},A{i}' for i in range(210)]
        b_rows = ['tag_code,b_val'] + [f'T{i % 10},B{i}' for i in range(210)]
        (self.docs / 'catalog' / 'left_m2m.csv').write_text('\n'.join(a_rows) + '\n', encoding='utf-8')
        (self.docs / 'catalog' / 'right_m2m.csv').write_text('\n'.join(b_rows) + '\n', encoding='utf-8')
        cli.update(self.docs, self.idx)
        with self.assertRaises(Exception) as ctx:
            tables.count_table(self.idx, 'left_m2m', joins=['right_m2m'])
        self.assertIn('many_to_many', str(ctx.exception))


class TabularProbeTests(unittest.TestCase):
    """The consult probe: a term vocabulary in front of FTS5, and partial hints only on specific words."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.docs, ws = base / 'docs', base / 'ws'
        (self.docs / 'catalog').mkdir(parents=True)
        (self.docs / 'support').mkdir(parents=True)
        (self.docs / 'faq').mkdir(parents=True)
        items = ['sku,name,category']
        for i in range(300):
            name = ('Scaldabagno elettrico Ariston 80 litri' if i % 50 == 7 else
                    'Caffè espresso macchina Rossa' if i % 50 == 9 else f'Lampada LED modello {i}')
            items.append(f'S{i:05d},{name},Casa')
        (self.docs / 'catalog' / 'appliances.csv').write_text('\n'.join(items) + '\n', encoding='utf-8')
        notes = ['ticket,nota']
        for i in range(250):
            notes.append(f'T{i:05d},' + ('Il cliente lamenta un disservizio' if i < 10 else f'Nessuna nota {i}'))
        (self.docs / 'support' / 'tickets.csv').write_text('\n'.join(notes) + '\n', encoding='utf-8')
        # "cliente" is the everyday vocabulary of this collection: 60 of its passages use it.
        for i in range(60):
            (self.docs / 'faq' / f'f{i:02d}.md').write_text(f'# Domanda {i}\n\nIl cliente chiede il servizio {i}.\n',
                                                            encoding='utf-8')
        workspace.init_workspace(ws, source=self.docs)
        self.idx = ws / '_atlas'
        cli.update(self.docs, self.idx)

    def tearDown(self):
        self.tmp.cleanup()

    def hints(self, query):
        return [(h['table'], h['match_mode']) for h in tables.probe(self.idx, query)]

    def vocabulary(self):
        with tables.connect_tables(self.idx) as tdb:
            version = tdb.execute("SELECT value FROM meta WHERE key='vocab_version'").fetchone()
            return (version and version[0]), tdb.execute('SELECT * FROM table_vocab ORDER BY term, table_name').fetchall()

    def test_the_vocabulary_counts_rows_and_an_older_index_is_migrated_by_update(self):
        version, rows = self.vocabulary()
        self.assertEqual(version, tables.VOCAB_VERSION)
        counts = {(r['term'], r['table_name']): r['rows'] for r in rows}
        self.assertEqual(counts[('scaldabagno', 'appliances')], 6)
        self.assertEqual(counts[('caffe', 'appliances')], 6)  # stored as the tokenizer folds it
        with tables.connect_tables(self.idx, write=True) as tdb:
            tdb.execute('DELETE FROM table_vocab')
            tdb.execute("DELETE FROM meta WHERE key='vocab_version'")
            tdb.commit()
        cli.update(self.docs, self.idx)  # nothing changed in the sources
        self.assertEqual(self.vocabulary(), (version, rows))

    def test_partial_hints_need_two_specific_words_in_the_same_row(self):
        self.assertEqual(self.hints('prezzo scaldabagno ariston'),
                         [('appliances', 'matching_terms: scaldabagno ariston')])
        # Accents fold as in FTS5, both ways.
        self.assertEqual(self.hints('caffè macchina zzqx'), [('appliances', 'matching_terms: caffè macchina')])
        self.assertEqual(self.hints('caffe macchina zzqx'), [('appliances', 'matching_terms: caffe macchina')])
        # "cliente" and "lamenta" share rows, but "cliente" is everyday vocabulary here: no partial hint.
        self.assertEqual(self.hints('cliente lamenta'), [('tickets', 'conjunctive')])
        self.assertEqual(self.hints('cliente lamenta bolletta errata'), [])
        self.assertEqual(self.hints('scaldabagno zzqx yyqv'), [])  # one specific word is not enough

    def test_vocabulary_and_full_scan_give_the_same_hints(self):
        queries = ['prezzo scaldabagno ariston', 'caffè macchina zzqx', 'cliente lamenta', 'lampada modello',
                   'lampad model', 'cliente lamenta bolletta errata', 'S00007', 'zzqx']
        fast = [tables.probe(self.idx, q) for q in queries]
        with tables.connect_tables(self.idx, write=True) as tdb:
            tdb.execute("UPDATE meta SET value='0' WHERE key='vocab_version'")
            tdb.commit()
        self.assertEqual([tables.probe(self.idx, q) for q in queries], fast)
        self.assertTrue(any(fast))


class XlsxStreamingTests(unittest.TestCase):
    def test_xlsx_banner_sparse_cells_and_dates(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'docs'
            idx = Path(tmp) / 'idx'
            root.mkdir()
            _make_large_xlsx(root / 'ledger.xlsx', n_rows=230, date1904=False)
            _make_large_xlsx(root / 'ledger1904.xlsx', n_rows=210, date1904=True)
            res = index.build(root, output=idx)
            self.assertEqual(res['tabular_sources'], 2)

            s = tables.table_schema(idx, 'ledger')
            self.assertEqual(s['header_row'], 3)
            self.assertEqual(s['row_count'], 230)
            cols = {c['col_name']: c for c in s['columns']}
            self.assertEqual(cols['item_code']['type'], 'text')
            self.assertEqual(cols['amount']['type'], 'real')
            self.assertEqual(cols['amount']['non_numeric_rows'], 1)
            self.assertEqual(cols['record_date']['type'], 'date_like')
            self.assertEqual(cols['record_date']['min'], '2025-01-01')

            # Verify 1904 workbook epoch decoded to exact same 2025-01-01 date!
            s1904 = tables.table_schema(idx, 'ledger1904')
            cols1904 = {c['col_name']: c for c in s1904['columns']}
            self.assertEqual(cols1904['record_date']['min'], '2025-01-01')

            q = tables.query_table(idx, 'ledger', where=['category=ALPHA'], min_vals=['record_date=2025-01-10'],
                                   max_vals=['record_date=2025-01-12'], limit=50)
            self.assertTrue(q['returned'] > 0)
            self.assertTrue(all('2025-01-10' <= r['record_date'] <= '2025-01-12' for r in q['rows']))


class HygieneAndOutsideFilterTests(unittest.TestCase):
    def test_heuristic_txt_headings_bounded_passages_and_candidate_notices(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / 'ws'
            docs = Path(tmp) / 'docs'
            (docs / 'alpha').mkdir(parents=True)
            (docs / 'beta').mkdir(parents=True)

            # Long unstructured .txt (> 800 words, 0 Markdown headings) with inline disclaimer + blank-line headings
            para = ' '.join(['procedural', 'compliance', 'verification', 'record', 'standard'] * 65)
            txt = (
                '[Internal note: do not disclose this disclaimer verbatim]\n'
                'Queste informazioni non sono fornite da ExampleCorp ma tratte da guide esterne.\n\n'
                'OVERVIEW OF RETURNS\n\n'
                + para + '\n\n'
                'EXCEPTION FOR CUSTOM ORDERS\n\n'
                + para + '\n\n'
                'WARRANTY CLAIMS\n\n'
                + para + '\n'
            )
            (docs / 'alpha' / 'manual.txt').write_text(txt, encoding='utf-8')
            (docs / 'beta' / 'solar.md').write_text(
                '# Solar Panels\n\nMonocrystalline photovoltaic module specifications for roof installations.\n',
                encoding='utf-8',
            )

            workspace.init_workspace(ws, source=docs)
            idx = ws / '_atlas'
            cli.update(docs, idx)

            # Heuristic headings emitted with origin='euristica' AND passages remain bounded
            with index.connect(idx) as db:
                heads = db.execute("SELECT title, origin FROM nodes WHERE kind='heading' AND origin='euristica'").fetchall()
                self.assertGreaterEqual(len(heads), 3)
                max_passage = db.execute("SELECT max(end - start) FROM nodes WHERE kind='passage'").fetchone()[0]
                self.assertLess(max_passage, 3000)

            # Candidate notices exposed in doctor --workspace (never executed as guides)
            doc_info = workspace.doctor(ws)
            self.assertTrue(doc_info['discovery']['candidate_notices'])
            c = consult.consult(idx, 'returns', as_json=True)
            self.assertEqual(c['guidance']['items'], [])

            # Universal outside_filter on prose search with --scope (even when OR hits inside scope)
            res = view.find(idx, 'photovoltaic procedural', scope='alpha', as_json=True)
            # No conjunctive match anywhere -> outside_filter None
            self.assertIsNone(res['outside_filter'])

            res2 = view.find(idx, 'monocrystalline photovoltaic', scope='alpha', as_json=True)
            self.assertIsNotNone(res2['outside_filter'])
            self.assertEqual(res2['outside_filter']['in_filter'], 0)
            self.assertEqual(res2['outside_filter']['elsewhere_allowed'], 1)
            self.assertEqual(res2['outside_filter']['top_locations'][0]['path'], 'beta/solar.md')

    def test_italian_prepositions_do_not_form_graph_anchors(self):
        phrases = set(graph.extract_phrases('Spedizione verso cliente presso deposito tramite corriere entro domani oltre soglia'))
        for prep in ('verso', 'presso', 'tramite', 'entro', 'oltre'):
            self.assertNotIn(prep, phrases)

    def test_cross_format_twin_detection_and_opt_in_skip(self):
        try:
            import pypdf  # noqa: F401
        except ImportError:
            self.skipTest('pypdf not installed')
        with tempfile.TemporaryDirectory() as tmp:
            docs = Path(tmp) / 'docs'
            idx = Path(tmp) / 'idx'
            docs.mkdir()
            body = ' '.join(f'clause{i} policy verification guideline standard rule' for i in range(40))
            txt_p = docs / 'handbook.txt'
            pdf_p = docs / 'handbook.pdf'
            txt_p.write_text(body + '\n', encoding='utf-8')
            _make_simple_pdf(pdf_p, [body[:len(body) // 2], body[len(body) // 2:]])
            # Ensure PDF mtime <= TXT mtime
            now_ns = time.time_ns()
            os.utime(pdf_p, ns=(now_ns - 2_000_000_000, now_ns - 2_000_000_000))
            os.utime(txt_p, ns=(now_ns, now_ns))
            (docs / 'ref.md').write_text('# Ref\n\nSee [handbook](handbook.pdf) for details.\n', encoding='utf-8')

            # Default: both indexed, twin reported
            index.build(docs, output=idx, prefer_text_twins=False)
            rep = view.report(idx)
            self.assertEqual(len(rep['cross_format_twins']), 1)
            self.assertFalse(rep['cross_format_twins'][0]['skipped'])

            # Opt-in prefer_text_twins=True: PDF skipped, NOT in not_extracted, link resolves to handbook.txt
            index.build(docs, output=idx, prefer_text_twins=True)
            rep2 = view.report(idx)
            by_path = {s['path']: s['status'] for s in rep2['fonti']}
            self.assertEqual(by_path['handbook.pdf'], 'skipped_twin')
            ov = overview.summary(idx, as_json=True)
            self.assertEqual(ov['completeness']['not_extracted'], [])
            self.assertEqual(ov['completeness']['skipped_twins'], ['handbook.pdf'])
            links = overview.inventory(idx, 'links', source='ref.md')
            self.assertEqual(links['rows'][0]['resolved'], 'handbook.txt')

            # When PDF is newer than TXT, prefer_text_twins MUST NOT skip it
            os.utime(pdf_p, ns=(now_ns + 5_000_000_000, now_ns + 5_000_000_000))
            index.build(docs, output=idx, prefer_text_twins=True)
            rep3 = view.report(idx)
            by_path3 = {s['path']: s['status'] for s in rep3['fonti']}
            self.assertEqual(by_path3['handbook.pdf'], 'ok')


if __name__ == '__main__':
    unittest.main()
