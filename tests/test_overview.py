"""The view from above: what the whole collection states, counted and listed with its evidence."""
import contextlib
import hashlib
import io
import json
from pathlib import Path
import tempfile
import unittest

from atlas_core import census, overview
from atlas_core.cli import main, update
from atlas_core.common import AtlasError
from atlas_core.consult import consult
from atlas_core.index import connect
from atlas_core.view import resolve
from tests.fixtures import life, put


class LifeCorpus(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='synapse_overview_')
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.source = life(self.root / 'docs')
        self.index = self.root / 'index'
        update(self.source, self.index)

    def groups(self, *args, **kwargs):
        return {g['value']: g['documents'] for g in overview.inventory(self.index, *args, **kwargs)['groups']}

    def stated_bytes(self, row):
        """The bytes of the normalized text a row points at."""
        with connect(self.index) as db:
            cache = db.execute('SELECT cache FROM sources WHERE path=?', (row['path'],)).fetchone()[0]
        return (self.index / cache).read_bytes()[row['bytes'][0]:row['bytes'][1]]

    def cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            status = main([*args, '--indice', str(self.index)])
        return status, out.getvalue(), err.getvalue()


class ExtractorTests(unittest.TestCase):
    def test_front_matter_keys_lists_and_quotes(self):
        text = '---\ntitle: "A: B"\ntags:\n  - one\n  - "two words"\nrefs: [a, "b c"]\nempty:\n---\nbody\n'
        found = [(f['key'], f['value']) for f in census.front_matter(text)[0]]
        self.assertEqual(found, [('title', 'A: B'), ('tags', 'one'), ('tags', 'two words'),
                                 ('refs', 'a'), ('refs', 'b c'), ('empty', '')])

    def test_text_without_a_closed_front_matter_has_no_fields(self):
        self.assertEqual(census.front_matter('---\nkey: value\nno closing fence\n')[0], [])
        self.assertEqual(census.front_matter('# Title\n\n---\nkey: value\n---\n')[0], [])

    def test_dates_keep_the_precision_that_was_written(self):
        found = {(d['value'], d['key']) for d in census.find_dates(
            'On 2026-05-07, il 7 maggio 2026, in agosto 2025, 03/02/2024, May 7, 2026 and since 1993; code SPEC-2024 and 12345.')}
        self.assertEqual(found, {('2026-05-07', 'day'), ('2025-08', 'month'), ('2024-02-03', 'day'), ('1993', 'year')})

    def test_names_are_capitalised_words_and_their_position_is_recorded(self):
        found = {(n['value'], n['mid']) for n in census.find_names('Today I met Anna Rossi and the MDM team. Anna left.')}
        self.assertIn(('Anna Rossi', True), found)
        self.assertIn(('MDM', True), found)
        self.assertIn(('Anna', False), found)
        self.assertIn(('Today', False), found)

    def test_links_wiki_markdown_and_bare_addresses(self):
        found = [(l['key'], l['value']) for l in census.find_links(
            'See [[Page One|alias]] and [[other#part]], [text](../a/b.md#x), https://example.org/x.')]
        self.assertEqual(found, [('wikilink', 'Page One'), ('wikilink', 'other'), ('markdown', '../a/b.md'),
                                 ('url', 'https://example.org/x')])

    def test_a_date_in_a_file_name_is_found_wherever_it_stands(self):
        dates = {name: (census.file_date(name) or {}).get('value') for name in (
            'journal/2024-03-12.md', 'notes_2024-03-12 call.txt', 'zzz-2023-12-31.md', '12-03-2024 visit.md', '20240312.md',
            'report-2024-03.md', 'chapter-12.md', 'v2.10.3.md', 'build-20241340.txt')}
        self.assertEqual(dates, {'journal/2024-03-12.md': '2024-03-12', 'notes_2024-03-12 call.txt': '2024-03-12',
                                 'zzz-2023-12-31.md': '2023-12-31', '12-03-2024 visit.md': '2024-03-12', '20240312.md': '2024-03-12',
                                 'report-2024-03.md': '2024-03', 'chapter-12.md': None, 'v2.10.3.md': None, 'build-20241340.txt': None})

    def test_code_in_double_brackets_is_not_a_link(self):
        line = 'Use df[["Nome", "Età"]] or rows[[' + "'a'" + ']], then see [[real page]].'
        self.assertEqual([(l['key'], l['value']) for l in census.find_links(line)], [('wikilink', 'real page')])


class CensusTests(LifeCorpus):
    def test_wikilink_syntax_outside_notes_is_not_a_link(self):
        put(self.source / 'tool.py', 'rows = [[marco]]\nprint(rows)\n')
        update(self.source, self.index)
        self.assertEqual(overview.inventory(self.index, 'links', source='tool.py')['rows'], [])
        self.assertEqual(overview.inventory(self.index, 'links')['totals']['links'], 9)

    def test_a_word_capitalised_mostly_at_the_start_of_sentences_is_not_listed_as_a_name(self):
        put(self.source / 'log.txt', 'Summary of Monday.\nSummary of Tuesday.\nSummary of Wednesday.\n'
                                     'Summary of Thursday.\nOnly the last Summary was long.\n')
        update(self.source, self.index)
        self.assertEqual({g['value'] for g in overview.inventory(self.index, 'names')['groups']}, {'Marco', 'Sara'})
        every = {g['value']: g for g in overview.inventory(self.index, 'names', every=True)['groups']}
        self.assertEqual((every['Summary']['occurrences'], every['Summary']['inside_sentences']), (5, 1))

    def test_front_matter_fields_are_counted_per_document(self):
        data = overview.inventory(self.index, 'fields', 'status')
        self.assertEqual({g['value']: g['documents'] for g in data['groups']}, {'draft': 3, 'stable': 1, 'verified': 1})
        self.assertEqual(data['missing']['documents'], 4)
        self.assertEqual(sorted(data['missing']['paths']),
                         ['journal/2024-01-15.md', 'journal/2024-02-03.md', 'journal/2025-03-10.md', 'notes.txt'])

    def test_field_rows_point_at_the_bytes_that_state_them(self):
        data = overview.inventory(self.index, 'fields', 'status', 'draft')
        self.assertEqual(sorted(r['path'] for r in data['rows']),
                         ['wiki/orphan.md', 'wiki/people/marco.md', 'wiki/projects.md'])
        for row in data['rows']:
            raw = self.stated_bytes(row)
            self.assertEqual(raw.decode('utf-8'), 'status: draft')
            self.assertEqual(hashlib.sha256(raw).hexdigest(), row['sha256'])
            self.assertTrue(row['verified'])
            with connect(self.index) as db:
                self.assertEqual(resolve(db, row['ref'])['kind'], 'passage')

    def test_list_valued_fields_count_each_item(self):
        self.assertEqual(self.groups('fields', 'tags'), {'work': 2, 'family': 1, 'health': 1})

    def test_field_keys_are_listed_with_how_many_documents_state_them(self):
        self.assertEqual(self.groups('fields'), {'mood': 3, 'tags': 2, 'type': 5, 'status': 5, 'updated': 3})

    def test_wikilinks_and_markdown_links_resolve_to_documents(self):
        data = overview.inventory(self.index, 'links')
        self.assertEqual(data['totals'], {'links': 9, 'resolved': 7, 'missing': 1, 'ambiguous': 0, 'external': 1})
        to_marco = overview.inventory(self.index, 'links', to='wiki/people/marco.md')
        self.assertEqual(sorted(r['path'] for r in to_marco['rows']), ['wiki/index.md', 'wiki/projects.md'])
        self.assertEqual(self.stated_bytes(next(r for r in to_marco['rows'] if r['path'] == 'wiki/index.md')).decode(), '[[marco]]')

    def test_documents_are_ranked_by_how_many_others_link_to_them(self):
        self.assertEqual(self.groups('links'), {'wiki/people/marco.md': 2, 'wiki/people/sara.md': 2,
                                                'wiki/projects.md': 2, 'journal/2024-01-15.md': 1})

    def test_orphans_are_documents_nobody_links_to(self):
        data = overview.inventory(self.index, 'links', orphans=True)
        self.assertEqual([r['path'] for r in data['rows']],
                         ['journal/2024-02-03.md', 'journal/2025-03-10.md', 'notes.txt', 'wiki/index.md', 'wiki/orphan.md'])

    def test_the_python_client_forwards_every_overview_switch(self):
        from atlas_core.client import SynapseClient
        kb = SynapseClient(None, index=self.index)
        for args, kwargs in (({'orphans': True}, {'orphans': True}), ({'broken': True}, {'broken': True}),
                             ({'to': 'wiki/people/marco.md'}, {'to': 'wiki/people/marco.md'}),
                             ({'to': str(self.source / 'wiki/people/marco.md')}, {'to': 'wiki/people/marco.md'})):
            self.assertEqual(kb.call_tool('overview', {'facet': 'links'} | args),
                             overview.inventory(self.index, 'links', **kwargs), args)

    def test_broken_links_name_where_they_are_cited(self):
        data = overview.inventory(self.index, 'links', broken=True)
        self.assertEqual([(r['path'], r['target']) for r in data['rows']], [('wiki/index.md', 'ghost')])

    def test_a_new_document_resolves_a_link_that_was_missing(self):
        put(self.source / 'wiki' / 'ghost.md', '# Ghost\n\nNow it exists.\n')
        update(self.source, self.index)
        data = overview.inventory(self.index, 'links')
        self.assertEqual((data['totals']['resolved'], data['totals']['missing']), (8, 0))

    def test_a_name_shared_by_two_documents_is_ambiguous_unless_one_is_next_to_the_link(self):
        put(self.source / 'archive' / 'marco.md', '# Marco, old page\n\nArchived.\n')
        update(self.source, self.index)
        # wiki/index.md says [[marco]] from a folder that holds neither page; wiki/projects.md uses a path.
        self.assertEqual(overview.inventory(self.index, 'links')['totals']['ambiguous'], 1)
        put(self.source / 'wiki' / 'people' / 'note.md', 'See [[marco]] here.\n')
        update(self.source, self.index)
        near = overview.inventory(self.index, 'links', source='wiki/people/note.md')
        self.assertEqual([r['resolved'] for r in near['rows']], ['wiki/people/marco.md'])

    def test_dates_in_text_by_year_and_document_dates(self):
        data = overview.inventory(self.index, 'dates')
        self.assertEqual({g['value']: g['documents'] for g in data['groups']}, {'2024': 2, '2025': 1})
        self.assertEqual(data['document_dates'], {'documents': 3, 'first': '2024-01-15', 'last': '2025-03-10'})
        rows = overview.inventory(self.index, 'dates', '2024')['rows']
        self.assertEqual([(r['path'], r['value']) for r in rows],
                         [('journal/2024-02-03.md', '2024-02-03'), ('journal/2025-03-10.md', '2024')])
        self.assertEqual(self.stated_bytes(rows[0]).decode(), '3 February 2024')

    def test_dates_stated_as_metadata_are_kept_apart_from_dates_in_the_text(self):
        self.assertEqual(self.groups('dates', metadata=True), {'2024': 2, '2025': 1})
        rows = overview.inventory(self.index, 'dates', '2025', metadata=True)['rows']
        self.assertEqual([(r['path'], r['value'], r['via']) for r in rows], [('wiki/index.md', '2025-03-11', 'updated')])

    def test_names_are_capitalised_terms_seen_inside_a_sentence(self):
        data = overview.inventory(self.index, 'names')
        names = {g['value']: g for g in data['groups']}
        self.assertEqual(set(names), {'Marco', 'Sara'})
        self.assertEqual((names['Marco']['documents'], names['Marco']['passages']), (4, 4))
        self.assertEqual((names['Marco']['first'], names['Marco']['last']), ('2024-01-15', '2024-02-03'))
        self.assertEqual((names['Sara']['first'], names['Sara']['last']), ('2024-01-15', '2025-03-10'))
        rows = overview.inventory(self.index, 'names', 'Marco')['rows']
        self.assertEqual(sorted(r['path'] for r in rows),
                         ['journal/2024-01-15.md', 'journal/2024-02-03.md', 'wiki/people/marco.md', 'wiki/projects.md'])
        self.assertTrue(all(self.stated_bytes(r).decode() == 'Marco' for r in rows))

    def test_relation_cues_are_listed_as_a_set_not_only_beside_a_passage(self):
        data = overview.inventory(self.index, 'relations')
        self.assertEqual({g['value']: g['rows'] for g in data['groups']}, {'exception': 2})
        rows = overview.inventory(self.index, 'relations', 'exception')['rows']
        self.assertEqual(sorted(r['path'] for r in rows), ['journal/2024-02-03.md', 'notes.txt'])
        text = self.stated_bytes(next(r for r in rows if r['path'] == 'notes.txt')).decode()
        self.assertEqual(text, 'Refunds are not possible except in case of injury.')

    def test_census_follows_an_edit_and_a_removal(self):
        file = self.source / 'wiki' / 'projects.md'
        file.write_text(file.read_text(encoding='utf-8').replace('status: draft', 'status: stable'), encoding='utf-8')
        update(self.source, self.index)
        self.assertEqual(self.groups('fields', 'status'), {'draft': 2, 'stable': 2, 'verified': 1})
        (self.source / 'wiki' / 'orphan.md').unlink()
        update(self.source, self.index)
        self.assertEqual(self.groups('fields', 'status'), {'draft': 1, 'stable': 2, 'verified': 1})

    def test_scope_limits_an_inventory_to_a_folder(self):
        self.assertEqual(self.groups('fields', 'status', scope='wiki/people'), {'draft': 1, 'stable': 1})
        data = overview.inventory(self.index, 'fields', 'status', scope='wiki/people')
        self.assertEqual((data['completeness']['sources'], data['missing']['documents']), (2, 0))

    def test_completeness_names_what_was_not_read(self):
        done = overview.inventory(self.index, 'fields', 'status')['completeness']
        self.assertEqual((done['sources'], done['read'], done['not_extracted']), (10, 9, ['legacy.doc']))
        self.assertFalse(done['complete'])
        self.assertTrue(overview.inventory(self.index, 'fields', 'status', scope='wiki')['completeness']['complete'])

    def test_a_source_changed_after_indexing_is_declared_with_the_count(self):
        put(self.source / 'notes.txt', 'Rewritten after the index was built.\n')
        done = overview.inventory(self.index, 'relations')['completeness']
        self.assertEqual(done['changed_since_index'], ['notes.txt'])
        self.assertFalse(done['complete'])

    def test_an_index_built_before_the_census_gains_it_without_reading_the_sources_again(self):
        with connect(self.index, write=True) as db:
            db.execute('DELETE FROM census')
            db.execute('DELETE FROM meta WHERE key="census"')
            db.commit()
        with self.assertRaises(AtlasError) as raised:
            overview.inventory(self.index, 'fields', 'status')
        self.assertIn('update', str(raised.exception))
        self.assertIsNone(consult(self.index, 'how many pages have status draft', as_json=True)['overview'])
        result = update(self.source, self.index)
        # Nine readable sources stay as they are; the unreadable one is retried at every update, as before.
        self.assertEqual((result['invariati'], result['aggiornati'], result['nuovi']), (9, 1, 0))
        self.assertEqual(self.groups('fields', 'status'), {'draft': 3, 'stable': 1, 'verified': 1})
        self.assertEqual(overview.inventory(self.index, 'links')['totals']['resolved'], 7)

    def test_unknown_facet_is_an_error_that_lists_the_choices(self):
        with self.assertRaises(AtlasError) as raised:
            overview.inventory(self.index, 'weather')
        self.assertIn('fields', str(raised.exception))

    def test_rows_are_paginated_with_a_cursor(self):
        first = overview.inventory(self.index, 'names', 'Marco', limit=3)
        self.assertEqual((len(first['rows']), first['total'], first['continua_offset']), (3, 4, 3))
        rest = overview.inventory(self.index, 'names', 'Marco', limit=3, offset=3)
        self.assertEqual((len(rest['rows']), rest['continua_offset']), (1, None))


class SummaryTests(LifeCorpus):
    def test_compact_coverage_and_materialized_counts_match_full_and_legacy(self):
        for n in range(12):
            put(self.source / f'archive/old-{n}.doc', 'unread fixture')
        update(self.source, self.index)
        pairs = [{'pdf': f'archive/scan-{n}.pdf', 'text': f'archive/scan-{n}.md', 'skipped': False} for n in range(8)]
        with connect(self.index, write=True) as db:
            db.execute("INSERT OR REPLACE INTO meta VALUES('twins', ?)", (json.dumps(pairs),))
        compact = overview.summary(self.index, as_json=True)
        full = overview.summary(self.index, as_json=True, full=True)
        self.assertEqual(compact['completeness']['path_counts']['not_extracted'], 13)
        self.assertEqual(len(compact['completeness']['not_extracted']), 6)
        self.assertEqual(len(full['completeness']['not_extracted']), 13)
        self.assertEqual((compact['twin_count'], len(compact['cross_format_twins'])), (8, 6))
        self.assertEqual(full['cross_format_twins'], pairs)
        self.assertIn('more pair(s): overview --full --json', overview.summary(self.index, budget=200000))
        with connect(self.index, write=True) as db:
            db.execute("DELETE FROM meta WHERE key='root_summary_edition'")
        self.assertEqual(compact, overview.summary(self.index, as_json=True))

    def test_summary_names_every_facet_with_its_total(self):
        data = overview.summary(self.index, as_json=True)
        self.assertEqual(data['collection']['sources'], 10)
        self.assertEqual(data['completeness']['not_extracted'], ['legacy.doc'])
        self.assertEqual({f['value']: f['documents'] for f in data['fields'] if f['key'] == 'status'},
                         {'draft': 3, 'stable': 1, 'verified': 1})
        self.assertEqual((data['links']['resolved'], data['links']['orphans'], data['links']['missing']), (7, 5, 1))
        self.assertEqual(data['time']['document_dates'], {'documents': 3, 'first': '2024-01-15', 'last': '2025-03-10'})
        self.assertEqual([n['value'] for n in data['names']], ['Marco', 'Sara'])
        self.assertEqual(data['relations'], {'exception': 2})
        self.assertEqual(sorted(f['folder'] for f in data['folders']), ['', 'journal', 'wiki'])

    def test_summary_text_is_bounded_and_says_how_to_go_deeper(self):
        for budget in (1200, 3000, 8000):
            text = overview.summary(self.index, budget=budget)
            self.assertLessEqual(len(text), budget)
            self.assertIn('legacy.doc', text)
        self.assertIn('overview fields status', overview.summary(self.index, budget=8000))

    def test_the_map_is_also_a_file_a_person_can_open(self):
        text = (self.index / 'panorama.md').read_text(encoding='utf-8')
        for expected in ('legacy.doc', 'status (5 documents): draft 3', 'Marco', '5 documents nobody links to'):
            self.assertIn(expected, text)
        self.assertIn('panorama.md', (self.index / 'index.md').read_text(encoding='utf-8'))
        put(self.source / 'wiki' / 'orphan.md', '---\ntype: note\nstatus: stable\n---\n\n# Forgotten\n\nNothing links here.\n')
        update(self.source, self.index)
        self.assertIn('status (5 documents): draft 2', (self.index / 'panorama.md').read_text(encoding='utf-8'))

    def test_a_new_workspace_tells_the_agent_which_command_answers_which_question(self):
        from atlas_core.workspace import init_workspace
        work = init_workspace(self.root / 'work', source=self.source)
        text = (work / 'AGENTS.md').read_text(encoding='utf-8')
        for expected in ('atlas.py consult', 'atlas.py overview', 'atlas.py study', 'atlas.py insight', 'how many'):
            self.assertIn(expected, text)

    def test_headings_stated_by_documents_are_the_table_of_contents(self):
        data = overview.summary(self.index, scope='wiki', as_json=True)
        titles = {d['path']: d['headings'] for folder in data['folders'] for d in folder['documents']}
        self.assertEqual(titles['wiki/people/sara.md'], ['Sara', 'Role'])

    def test_commands_in_both_languages(self):
        status, out, err = self.cli('overview', 'fields', 'status')
        self.assertEqual(status, 0, err)
        self.assertIn('draft: 3', out)
        status, out, err = self.cli('panorama', 'campi', 'status=draft', '--json')
        self.assertEqual(status, 0, err)
        self.assertEqual(len(json.loads(out)['rows']), 3)
        status, out, err = self.cli('panorama', 'collegamenti', '--orfani', '--json')
        self.assertEqual(status, 0, err)
        self.assertEqual(len(json.loads(out)['rows']), 5)


class QuestionTests(LifeCorpus):
    def test_a_counting_question_gets_the_count_not_three_passages(self):
        data = consult(self.index, 'how many pages have status draft', as_json=True)
        hint = next(h for h in data['overview']['hints'] if h['facet'] == 'fields')
        self.assertEqual((hint['key'], hint['value'], hint['documents']), ('status', 'draft', 3))
        self.assertEqual(hint['command'], 'overview fields status=draft')
        self.assertFalse(data['overview']['completeness']['complete'])
        text = consult(self.index, 'how many pages have status draft')
        self.assertLess(text.index('VIEW FROM ABOVE'), text.index('# Consult'))
        self.assertIn('status = draft: 3 documents', text)

    def test_an_italian_counting_question_is_recognised(self):
        data = consult(self.index, 'quante pagine hanno status draft', as_json=True)
        self.assertTrue(any(h['value'] == 'draft' for h in data['overview']['hints']))

    def test_a_question_about_a_person_gets_the_census_of_that_name(self):
        data = consult(self.index, 'in how many documents does Marco appear', as_json=True)
        hint = next(h for h in data['overview']['hints'] if h['facet'] == 'names')
        self.assertEqual((hint['value'], hint['documents']), ('Marco', 4))

    def test_an_ordinary_question_is_not_cluttered(self):
        data = consult(self.index, 'Marco budget', as_json=True)
        self.assertIsNone(data['overview'])
        self.assertNotIn('VIEW FROM ABOVE', consult(self.index, 'Marco budget'))


class GraphTests(LifeCorpus):
    def test_a_wikilink_is_a_reference_the_document_states(self):
        with connect(self.index) as db:
            rows = db.execute('SELECT s.path src,t.path dst,d.origin FROM dependencies d '
                              'JOIN nodes a ON a.id=d.src JOIN sources s ON s.id=a.sid '
                              'JOIN nodes b ON b.id=d.dst JOIN sources t ON t.id=b.sid '
                              'WHERE d.kind="riferimento_esplicito"').fetchall()
        found = {(r['src'], r['dst']) for r in rows if r['origin'] == 'reference'}
        self.assertIn(('wiki/index.md', 'wiki/people/marco.md'), found)
        self.assertIn(('wiki/people/marco.md', 'journal/2024-01-15.md'), found)
        self.assertNotIn(('wiki/index.md', 'wiki/orphan.md'), found)

    def test_a_link_leads_to_the_text_of_a_page_not_to_its_front_matter(self):
        with connect(self.index) as db:
            row = db.execute('SELECT b.crumbs FROM dependencies d JOIN nodes a ON a.id=d.src JOIN sources s ON s.id=a.sid '
                             'JOIN nodes b ON b.id=d.dst JOIN sources t ON t.id=b.sid '
                             'WHERE s.path="wiki/index.md" AND t.path="wiki/people/marco.md"').fetchone()
        self.assertEqual(json.loads(row['crumbs']), ['Marco'])


if __name__ == '__main__':
    unittest.main()
