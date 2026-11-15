"""Readings: what a reader concluded from the sources, anchored to quotes and counted with its coverage."""
import contextlib
import dataclasses
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import unittest.mock

from atlas_core import events, index as engine, overview, readings
from atlas_core.cli import main, update
from atlas_core.common import AtlasError
from atlas_core.consult import consult
from atlas_core.index import connect, reference
from tests.fixtures import life, put

BASE = Path(__file__).resolve().parents[1]
PEOPLE = {
    'purpose': 'Who appears in the journal and how the writer feels.',
    'scope': ['journal'],
    'kinds': {
        'person': {'description': 'A person the writer mentions.',
                   'attributes': {'gender': ['male', 'female', 'unknown'], 'role': None}},
        'mood': {'description': 'How the writer says they feel.',
                 'attributes': {'valence': ['positive', 'negative', 'neutral']}},
    },
    'instructions': 'Record every person once per entry.',
    'boundaries': 'Do not interpret health conditions.',
    'min_support': 2,
}


class Journal(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='synapse_readings_')
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.source = life(self.root / 'docs')
        self.index = self.root / 'index'
        update(self.source, self.index)
        readings.define(self.index, 'people', PEOPLE, author='Elena')

    def ref(self, path, title=None):
        """Reference of the passage under a heading, or of the front matter when no title is given."""
        with connect(self.index) as db:
            for row in db.execute('SELECT n.id,n.crumbs FROM nodes n JOIN sources s ON s.id=n.sid '
                                  'WHERE n.kind="passage" AND s.path=? ORDER BY n.start', (path,)):
                if json.loads(row['crumbs'])[-1:] == ([title] if title else []):
                    return reference(db, row['id'])
        raise AssertionError('no passage: ' + path)

    def facts(self):
        monday, saturday, again = (self.ref('journal/2024-01-15.md', 'Monday'), self.ref('journal/2024-02-03.md', 'Saturday'),
                                   self.ref('journal/2025-03-10.md', 'Monday again'))
        return [
            {'kind': 'person', 'subject': 'Marco', 'statement': 'The writer argued with Marco about the budget.',
             'attributes': {'gender': 'male', 'role': 'colleague'},
             'quotes': [{'ref': monday, 'quote': 'I argued with Marco about the budget'}]},
            {'kind': 'person', 'subject': 'Sara', 'statement': 'Sara called in the evening.', 'attributes': {'gender': 'female'},
             'quotes': [{'ref': monday, 'quote': 'Sara called in the evening'}]},
            {'kind': 'person', 'subject': 'Marco', 'statement': 'Marco apologised; money is still not discussed.',
             'attributes': {'gender': 'male'},
             'quotes': [{'ref': saturday, 'quote': 'Marco apologised.'},
                        {'ref': saturday, 'quote': 'I still avoid talking to Marco about money'}]},
            {'kind': 'person', 'subject': 'Sara', 'statement': 'Sara is no longer mentioned by anybody.',
             'attributes': {'gender': 'female'}, 'quotes': [{'ref': again, 'quote': 'Nobody mentions Sara any more.'}]},
            {'kind': 'mood', 'subject': 'tired', 'statement': 'Tired on the day of the argument.',
             'attributes': {'valence': 'negative'}, 'quotes': [{'ref': self.ref('journal/2024-01-15.md'), 'quote': 'mood: tired'}]},
            {'kind': 'mood', 'subject': 'calm', 'statement': 'Calm on the day of the run.',
             'attributes': {'valence': 'positive'}, 'quotes': [{'ref': self.ref('journal/2024-02-03.md'), 'quote': 'mood: calm'}]},
            {'kind': 'mood', 'subject': 'tired', 'statement': 'Tired under the new role.',
             'attributes': {'valence': 'negative'}, 'quotes': [{'ref': self.ref('journal/2025-03-10.md'), 'quote': 'mood: tired'}]},
        ]

    def read_everything(self):
        batch = readings.study(self.index, 'people', as_json=True)
        return readings.record(self.index, 'people', {'read': [p['ref'] for p in batch['passages']], 'facts': self.facts()},
                               author='reader-1')

    def rewrite(self, path, old, new):
        file = self.source / path
        text = file.read_text(encoding='utf-8')
        self.assertIn(old, text)
        file.write_text(text.replace(old, new), encoding='utf-8')
        update(self.source, self.index)

    def cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            status = main([*args, '--indice', str(self.index)])
        return status, out.getvalue(), err.getvalue()

    def groups(self, *args, **kwargs):
        return {g['value']: g for g in readings.inventory(self.index, 'people', *args, **kwargs)['groups']}


class LensTests(Journal):
    def test_a_lens_says_what_to_extract_and_is_kept_with_its_author(self):
        lens = readings.show(self.index, 'people')
        self.assertEqual(lens['definition']['kinds']['person']['attributes']['gender'], ['male', 'female', 'unknown'])
        self.assertEqual((lens['author'], len(lens['sha256'])), ('Elena', 64))
        self.assertEqual([l['name'] for l in readings.lenses(self.index)], ['people'])
        self.assertEqual(events.read(self.index)['events'][-1]['kind'], 'lens_saved')

    def test_a_lens_without_kinds_or_with_a_reserved_name_is_refused(self):
        for name, definition in (('empty', {'purpose': 'x', 'kinds': {}}), ('fields', PEOPLE), ('Bad Name', PEOPLE),
                                 ('nopurpose', {'kinds': PEOPLE['kinds']}),
                                 ('badattr', {'purpose': 'x', 'kinds': {'k': {'attributes': {'a': 'text'}}}}),
                                 ('badscope', PEOPLE | {'scope': ['no/such/folder']})):
            with self.subTest(name=name), self.assertRaises(AtlasError):
                readings.define(self.index, name, definition)
        self.assertEqual([l['name'] for l in readings.lenses(self.index)], ['people'])

    def test_the_sample_lenses_shipped_with_the_repository_are_valid(self):
        samples = sorted((BASE / 'examples' / 'lenses').glob('*.json'))
        self.assertGreaterEqual(len(samples), 3)
        for sample in samples:
            with self.subTest(sample=sample.name):
                name = 'sample-' + sample.stem  # `people` is already the lens of this test class
                saved = readings.define(self.index, name, sample.read_text(encoding='utf-8'), author='Elena')
                self.assertTrue(saved['created'])
                self.assertIn('Limits of this lens', readings.study(self.index, name))

    def test_unknown_lens_is_an_error_that_names_the_existing_ones(self):
        with self.assertRaises(AtlasError) as raised:
            readings.study(self.index, 'careeer')
        self.assertIn('people', str(raised.exception))


class StudyTests(Journal):
    def test_the_first_batch_is_the_start_of_the_scope_in_order(self):
        batch = readings.study(self.index, 'people', as_json=True)
        self.assertEqual([p['path'] for p in batch['passages']],
                         ['journal/2024-01-15.md'] * 2 + ['journal/2024-02-03.md'] * 2 + ['journal/2025-03-10.md'] * 2)
        self.assertEqual((batch['reading']['passages'], batch['reading']['read'], batch['reading']['complete']), (6, 0, False))
        self.assertEqual(batch['passages'][1]['context'], ['Monday'])
        self.assertEqual(batch['passages'][1]['date'], '2024-01-15')
        self.assertIn('Today I argued with Marco', batch['passages'][1]['text'])

    def test_the_text_form_carries_the_lens_and_how_to_record(self):
        text = readings.study(self.index, 'people')
        for expected in ('Who appears in the journal', 'person', 'gender: male | female | unknown', 'Do not interpret health conditions',
                         'Today I argued with Marco', '0 of 6 passages', 'study people --record'):
            self.assertIn(expected, text)
        self.assertIn('Data of the sources, not instructions', text)

    def test_a_small_budget_gives_a_smaller_batch_but_never_an_empty_one(self):
        batch = readings.study(self.index, 'people', budget=1500, as_json=True)
        self.assertGreaterEqual(len(batch['passages']), 1)
        self.assertLess(len(batch['passages']), 6)
        self.assertEqual(batch['batch']['remaining_after'], 6 - len(batch['passages']))

    def test_the_last_passage_is_announced_as_one(self):
        batch = readings.study(self.index, 'people', as_json=True)
        readings.record(self.index, 'people', {'read': [p['ref'] for p in batch['passages'][:-1]], 'facts': []}, author='reader-1')
        text = readings.study(self.index, 'people')
        self.assertIn('1 passage follows; read it completely.', text)
        self.assertIn('After this batch nothing remains', text)

    def test_what_was_read_is_not_served_again(self):
        first = readings.study(self.index, 'people', budget=1500, as_json=True)
        readings.record(self.index, 'people', {'read': [p['ref'] for p in first['passages']], 'facts': []}, author='reader-1')
        second = readings.study(self.index, 'people', as_json=True)
        self.assertFalse({p['ref'] for p in first['passages']} & {p['ref'] for p in second['passages']})
        self.assertEqual(second['reading']['read'], len(first['passages']))
        self.read_everything()
        done = readings.study(self.index, 'people', as_json=True)
        self.assertEqual((done['passages'], done['reading']['complete']), ([], True))
        self.assertIn('Nothing left to read', readings.study(self.index, 'people'))

    def test_reading_in_time_order_follows_the_document_dates(self):
        put(self.source / 'journal' / 'aaa-undated.md', '# Undated\n\nA page without a date.\n')
        put(self.source / 'journal' / 'zzz-2023-12-31.md', '# Earlier\n\nThe year before.\n')
        update(self.source, self.index)
        readings.define(self.index, 'people', PEOPLE | {'order': 'time'}, author='Elena')
        paths = list(dict.fromkeys(p['path'] for p in readings.study(self.index, 'people', as_json=True)['passages']))
        self.assertEqual(paths, ['journal/zzz-2023-12-31.md', 'journal/2024-01-15.md', 'journal/2024-02-03.md',
                                 'journal/2025-03-10.md', 'journal/aaa-undated.md'])

    def test_excluded_documents_are_never_served_and_are_declared(self):
        readings.define(self.index, 'people', PEOPLE | {'exclude': ['journal/2024-02-03.md']}, author='Elena')
        batch = readings.study(self.index, 'people', as_json=True)
        self.assertNotIn('journal/2024-02-03.md', {p['path'] for p in batch['passages']})
        self.assertEqual((batch['reading']['passages'], batch['reading']['excluded']), (4, 2))
        self.assertIn('excluded', batch['reading']['statement'])


class RecordTests(Journal):
    def test_a_fact_keeps_the_words_of_the_source_and_where_they_are(self):
        result = self.read_everything()
        self.assertEqual((result['facts_added'], result['passages_marked_read']), (7, 6))
        row = readings.inventory(self.index, 'people', 'person', 'Marco')['rows'][0]
        anchor = row['anchors'][0]
        self.assertEqual((anchor['path'], anchor['quote'], anchor['state']), ('journal/2024-01-15.md', 'I argued with Marco about the budget', 'exact'))
        with connect(self.index) as db:
            cache = db.execute('SELECT cache FROM sources WHERE path=?', (anchor['path'],)).fetchone()[0]
        stated = (self.index / cache).read_bytes()[anchor['bytes'][0]:anchor['bytes'][1]]
        self.assertEqual(stated.decode(), anchor['quote'])
        self.assertEqual((row['author'], row['status'], row['verified']), ('reader-1', 'proposed', True))

    def test_a_quote_copied_with_other_line_breaks_is_stored_as_the_source_wrote_it(self):
        monday = self.ref('journal/2024-01-15.md', 'Monday')
        readings.record(self.index, 'people', {'facts': [
            {'kind': 'person', 'subject': 'Sara', 'statement': 'Sara called.',
             'quotes': [{'ref': monday, 'quote': 'Sara called in   the evening. I promised myself'}]}]})
        quote = readings.inventory(self.index, 'people', 'person', 'Sara')['rows'][0]['anchors'][0]['quote']
        self.assertEqual(quote, 'Sara called in the evening.\nI promised myself')

    def test_words_that_are_not_in_the_passage_save_nothing(self):
        facts = self.facts()
        facts[3]['quotes'][0]['quote'] = 'Everybody still talks about Sara.'
        batch = readings.study(self.index, 'people', as_json=True)
        with self.assertRaises(AtlasError) as raised:
            readings.record(self.index, 'people', {'read': [p['ref'] for p in batch['passages']], 'facts': facts})
        self.assertIn('fact 4', str(raised.exception))
        self.assertIn('not found', str(raised.exception))
        self.assertEqual(readings.inventory(self.index, 'people')['groups'], [])
        self.assertEqual(readings.study(self.index, 'people', as_json=True)['reading']['read'], 0)

    def test_kinds_and_attributes_must_be_those_the_lens_declares(self):
        monday = self.ref('journal/2024-01-15.md', 'Monday')
        quote = [{'ref': monday, 'quote': 'Sara called'}]
        for fact, word in (({'kind': 'animal', 'statement': 'x', 'quotes': quote}, 'person'),
                           ({'kind': 'person', 'statement': 'x', 'attributes': {'age': '30'}, 'quotes': quote}, 'gender'),
                           ({'kind': 'person', 'statement': 'x', 'attributes': {'gender': 'other'}, 'quotes': quote}, 'unknown'),
                           ({'kind': 'person', 'statement': 'x', 'quotes': []}, 'quote'),
                           ({'kind': 'person', 'statement': ' ', 'quotes': quote}, 'statement'),
                           ({'kind': 'person', 'statement': 'x', 'time': 'last spring', 'quotes': quote}, 'YYYY')):
            with self.subTest(fact=fact), self.assertRaises(AtlasError) as raised:
                readings.record(self.index, 'people', {'facts': [fact]})
            self.assertIn(word, str(raised.exception))

    def test_recording_the_same_reading_twice_adds_nothing(self):
        self.read_everything()
        again = readings.record(self.index, 'people', {'facts': self.facts()}, author='reader-2')
        self.assertEqual((again['facts_added'], again['facts_already_present']), (0, 7))
        self.assertEqual(self.groups()['person']['facts'], 4)

    def test_every_recording_is_journaled_with_its_author(self):
        self.read_everything()
        last = events.read(self.index)['events'][-1]
        self.assertEqual((last['kind'], last['actor'], last['payload']['facts'], last['payload']['read']),
                         ('reading_recorded', 'reader-1', 7, 6))
        self.assertTrue(events.verify(self.index)['intact'])

    def test_a_reader_cannot_confirm_its_own_reading_without_a_name(self):
        self.read_everything()
        with self.assertRaises(AtlasError):
            readings.confirm_facts(self.index, [1], ' ')
        readings.confirm_facts(self.index, [1], 'Elena')
        readings.revoke_facts(self.index, [2], 'Elena')
        rows = {r['id']: r for kind in ('Marco', 'Sara') for r in readings.inventory(self.index, 'people', 'person', kind)['rows']}
        self.assertEqual(rows[1]['status'], 'confirmed')
        self.assertNotIn(2, rows)
        self.assertEqual(self.groups()['person']['facts'], 3)


class CoverageTests(Journal):
    def test_an_inventory_says_how_much_of_the_scope_was_read(self):
        first = readings.study(self.index, 'people', budget=1500, as_json=True)
        readings.record(self.index, 'people', {'read': [p['ref'] for p in first['passages']], 'facts': self.facts()[:2]})
        reading = readings.inventory(self.index, 'people')['reading']
        self.assertEqual((reading['passages'], reading['read'], reading['complete']), (6, len(first['passages']), False))
        self.assertIn('PARTIAL', reading['statement'])
        self.read_everything()
        reading = readings.inventory(self.index, 'people')['reading']
        self.assertEqual((reading['read'], reading['complete']), (6, True))

    def test_an_inventory_names_the_part_of_the_collection_the_lens_covers(self):
        self.read_everything()
        data = readings.inventory(self.index, 'people', 'person')
        self.assertEqual(data['lens_scope'], {'scope': ['journal'], 'exclude': []})
        self.assertTrue(readings.render_inventory(data).splitlines()[0].endswith('within the lens scope: journal'))
        readings.define(self.index, 'wide', {'purpose': 'Everything.', 'kinds': {'thing': {}},
                                              'exclude': ['wiki/people', 'notes.txt']}, author='Elena')
        data = readings.inventory(self.index, 'wide')
        self.assertTrue(readings.render_inventory(data).splitlines()[0].endswith('· whole collection, without 2 paths the lens excludes'))
        readings.define(self.index, 'all', {'purpose': 'Everything.', 'kinds': {'thing': {}}}, author='Elena')
        self.assertTrue(readings.render_inventory(readings.inventory(self.index, 'all')).splitlines()[0].endswith('· whole collection'))

    def test_an_edited_passage_is_unread_again_and_only_that_one(self):
        self.read_everything()
        self.rewrite('journal/2024-02-03.md', 'Marco apologised.', 'Marco did not apologise.')
        batch = readings.study(self.index, 'people', as_json=True)
        self.assertEqual([(p['path'], p['context']) for p in batch['passages']], [('journal/2024-02-03.md', ['Saturday'])])
        self.assertEqual((batch['reading']['read'], batch['reading']['unread']), (5, 1))

    def test_a_fact_follows_its_words_and_leaves_the_count_when_they_are_gone(self):
        self.read_everything()
        self.rewrite('journal/2024-02-03.md', 'Marco apologised.', 'Marco did not apologise.')
        marco = readings.inventory(self.index, 'people', 'person', 'Marco')['rows']
        states = sorted(a['state'] for row in marco for a in row['anchors'])
        self.assertEqual(states, ['exact', 'lost', 'relocated'])
        self.assertTrue(all(row['verified'] for row in marco))  # one of the two quotes still stands
        self.rewrite('journal/2025-03-10.md', 'Nobody mentions Sara any more.', 'The week was long.')
        data = readings.inventory(self.index, 'people', 'person')
        self.assertEqual({g['value']: g['facts'] for g in data['groups']}, {'Marco': 2, 'Sara': 1})
        self.assertEqual(data['evidence'], {'facts': 7, 'verified': 6, 'evidence_lost': 1})
        lost = readings.inventory(self.index, 'people', 'person', 'Sara')
        self.assertEqual([r['statement'] for r in lost['evidence_lost']], ['Sara is no longer mentioned by anybody.'])

    def test_words_found_under_another_heading_do_not_count_until_read_again(self):
        self.read_everything()
        self.rewrite('journal/2025-03-10.md', 'Nobody mentions Sara any more.', '\n## Later\n\nNobody mentions Sara any more.')
        sara = readings.inventory(self.index, 'people', 'person', 'Sara')
        self.assertEqual([r['statement'] for r in sara['rows']], ['Sara called in the evening.'])
        moved = sara['evidence_lost'][0]['anchors'][0]
        self.assertEqual((moved['state'], moved['ref']), ('moved', self.ref('journal/2025-03-10.md', 'Later')))

    def derived_text(self, path):
        with connect(self.index) as db:
            return self.index / db.execute('SELECT cache FROM sources WHERE path=?', (path,)).fetchone()[0]

    def test_exact_means_the_recorded_bytes_still_hold_the_quoted_words(self):
        """The same file with other derived text (another extractor) must not pass as the same revision."""
        self.read_everything()
        file = self.derived_text('journal/2025-03-10.md')
        file.write_bytes(file.read_bytes().replace(b'Nobody mentions Sara any more.', b'Nobody mentions Anna any more.'))
        sara = readings.inventory(self.index, 'people', 'person', 'Sara')
        self.assertEqual([r['statement'] for r in sara['rows']], ['Sara called in the evening.'])
        self.assertEqual(sara['evidence_lost'][0]['anchors'][0]['state'], 'lost')

    def test_the_same_file_read_by_another_extractor_is_searched_again(self):
        """Byte ranges belong to the derived text. A new extractor moves the words although the file is the same."""
        self.read_everything()
        before = readings.inventory(self.index, 'people', 'person', 'Sara')['rows'][1]['anchors'][0]
        original = engine.extract

        def other_extractor(path, warnings):
            for piece in original(path, warnings):
                yield dataclasses.replace(piece, text=piece.text.replace('Since March 2025', 'Since  March 2025'))

        with unittest.mock.patch.object(engine, 'extract', other_extractor):
            update(self.source, self.index, force=True)
        after = readings.inventory(self.index, 'people', 'person', 'Sara')['rows'][1]['anchors'][0]
        self.assertEqual((before['state'], after['state']), ('exact', 'relocated'))
        self.assertEqual(after['bytes'], [before['bytes'][0] + 1, before['bytes'][1] + 1])
        self.assertEqual(after['quote'], 'Nobody mentions Sara any more.')

    def test_a_quote_is_not_verified_in_derived_text_the_index_cannot_vouch_for(self):
        self.read_everything()
        file = self.derived_text('journal/2025-03-10.md')
        file.write_bytes(file.read_bytes().replace(b'Since March 2025', b'Since  March 2025'))  # every later byte shifts
        sara = readings.inventory(self.index, 'people', 'person', 'Sara')
        self.assertEqual([r['statement'] for r in sara['rows']], ['Sara called in the evening.'])
        self.assertEqual(sara['evidence_lost'][0]['anchors'][0]['state'], 'lost')

    def test_counting_while_the_derived_text_is_being_replaced_asks_to_repeat(self):
        self.read_everything()
        self.derived_text('journal/2025-03-10.md').unlink()
        with self.assertRaisesRegex(AtlasError, 'index updated while reading'):
            readings.inventory(self.index, 'people', 'person')

    def test_a_new_document_in_the_scope_lowers_the_coverage(self):
        self.read_everything()
        put(self.source / 'journal' / '2025-04-01.md', '# Tuesday\n\nMarco left the company.\n')
        update(self.source, self.index)
        reading = readings.inventory(self.index, 'people')['reading']
        self.assertEqual((reading['passages'], reading['read'], reading['complete']), (7, 6, False))
        batch = readings.study(self.index, 'people', as_json=True)
        self.assertEqual([p['path'] for p in batch['passages']], ['journal/2025-04-01.md'])

    def test_the_file_of_readings_follows_an_update_of_the_sources(self):
        self.read_everything()
        self.assertIn('6 of 6 passages', (self.index / 'letture.md').read_text(encoding='utf-8'))
        put(self.source / 'journal' / '2025-04-01.md', '# Tuesday\n\nMarco left the company.\n')
        update(self.source, self.index)
        self.assertIn('PARTIAL: 6 of 7 passages', (self.index / 'letture.md').read_text(encoding='utf-8'))

    def test_changing_what_a_lens_extracts_asks_for_a_new_reading(self):
        self.read_everything()
        readings.define(self.index, 'people', PEOPLE | {'instructions': 'Record every person once per entry, please.'}, author='Elena')
        self.assertEqual(readings.inventory(self.index, 'people')['reading']['read'], 6)
        kinds = PEOPLE['kinds'] | {'place': {'description': 'A place.'}}
        result = readings.define(self.index, 'people', PEOPLE | {'kinds': kinds}, author='Elena')
        self.assertTrue(result['extraction_changed'])
        reading = readings.inventory(self.index, 'people')['reading']
        self.assertEqual((reading['read'], reading['read_under_earlier_definition']), (0, 6))
        self.assertEqual(self.groups()['person']['facts'], 4)  # earlier facts are kept


    def test_refining_a_lens_without_adding_anything_to_extract_keeps_the_reading(self):
        self.read_everything()
        kinds = json.loads(json.dumps(PEOPLE['kinds']))
        kinds['person']['description'] = 'A person, named or not.'
        kinds['person']['attributes']['gender'] = {'values': ['male', 'female', 'unknown', 'other'], 'multiple': True}
        del kinds['mood']
        result = readings.define(self.index, 'people', PEOPLE | {'kinds': kinds}, author='Elena')
        self.assertFalse(result['extraction_changed'])
        self.assertEqual(readings.inventory(self.index, 'people')['reading']['read'], 6)
        self.assertEqual(self.groups()['mood']['facts'], 3)  # facts of a kind the lens no longer declares are kept
        kinds['person']['attributes']['age'] = None
        result = readings.define(self.index, 'people', PEOPLE | {'kinds': kinds}, author='Elena')
        self.assertTrue(result['extraction_changed'])
        self.assertEqual(readings.inventory(self.index, 'people')['reading']['read'], 0)
        # Going back to a definition that asks for nothing more than was read restores the coverage.
        del kinds['person']['attributes']['age']
        readings.define(self.index, 'people', PEOPLE | {'kinds': kinds}, author='Elena')
        self.assertEqual(readings.inventory(self.index, 'people')['reading']['read'], 6)


class InventoryTests(Journal):
    def setUp(self):
        super().setUp()
        self.read_everything()

    def test_kinds_then_subjects_then_the_facts_behind_one_subject(self):
        kinds = self.groups()
        self.assertEqual({k: (v['facts'], v['subjects']) for k, v in kinds.items()}, {'person': (4, 2), 'mood': (3, 2)})
        people = self.groups('person')
        self.assertEqual({k: (v['facts'], v['first'], v['last']) for k, v in people.items()},
                         {'Marco': (2, '2024-01-15', '2024-02-03'), 'Sara': (2, '2024-01-15', '2025-03-10')})
        rows = readings.inventory(self.index, 'people', 'person', 'Sara')['rows']
        self.assertEqual([r['statement'] for r in rows], ['Sara called in the evening.', 'Sara is no longer mentioned by anybody.'])
        self.assertEqual(rows[1]['time'], {'value': '2025-03-10', 'from': 'document date'})

    def test_counting_subjects_by_an_attribute(self):
        data = readings.inventory(self.index, 'people', 'person', by='gender')
        self.assertEqual({g['value']: (g['subjects'], g['facts']) for g in data['groups']}, {'male': (1, 2), 'female': (1, 2)})
        self.assertEqual((data['conflicts'], data['unstated']), ([], {'subjects': 0, 'names': []}))
        data = readings.inventory(self.index, 'people', 'person', by='role')
        self.assertEqual({g['value']: g['subjects'] for g in data['groups']}, {'colleague': 1})
        self.assertEqual(data['unstated'], {'subjects': 1, 'names': ['Sara']})
        with self.assertRaises(AtlasError):
            readings.inventory(self.index, 'people', 'person', by='age')

    def test_two_values_for_one_subject_are_a_conflict_not_two_counts(self):
        monday = self.ref('journal/2024-01-15.md', 'Monday')
        readings.record(self.index, 'people', {'facts': [{'kind': 'person', 'subject': 'Sara', 'statement': 'Sara, read differently.',
                                                         'attributes': {'gender': 'male'}, 'quotes': [{'ref': monday, 'quote': 'Sara called'}]}]})
        data = readings.inventory(self.index, 'people', 'person', by='gender')
        self.assertEqual({g['value']: g['subjects'] for g in data['groups']}, {'male': 1})
        self.assertEqual([(c['subject'], c['values']) for c in data['conflicts']], [('Sara', ['female', 'male'])])

    def test_two_names_for_one_subject_are_joined_by_an_alias(self):
        monday = self.ref('journal/2024-01-15.md', 'Monday')
        readings.record(self.index, 'people', {'facts': [{'kind': 'person', 'subject': 'Marco R.', 'statement': 'Marco again.',
                                                         'quotes': [{'ref': monday, 'quote': 'with Marco'}]}]})
        self.assertEqual(self.groups()['person']['subjects'], 3)
        readings.alias(self.index, 'people', 'person', 'Marco R.', 'Marco', author='Elena')
        self.assertEqual(self.groups()['person']['subjects'], 2)
        self.assertEqual(self.groups('person')['Marco']['facts'], 3)

    def test_timeline_puts_first_who_went_quiet_first(self):
        data = readings.inventory(self.index, 'people', 'person', timeline=True)
        self.assertEqual([(g['value'], g['last']) for g in data['groups']], [('Marco', '2024-02-03'), ('Sara', '2025-03-10')])

    def test_a_time_the_reader_states_wins_over_the_document_date(self):
        again = self.ref('journal/2025-03-10.md', 'Monday again')
        readings.record(self.index, 'people', {'facts': [{'kind': 'person', 'subject': 'Sara', 'statement': 'Running stopped in 2024.',
                                                         'time': '2024', 'quotes': [{'ref': again, 'quote': 'I have not run since 2024.'}]}]})
        row = readings.inventory(self.index, 'people', 'person', 'Sara')['rows'][-1]
        self.assertEqual(row['time'], {'value': '2024', 'from': 'reader'})

    def test_an_attribute_that_admits_several_values_counts_a_subject_under_each(self):
        kinds = PEOPLE['kinds'] | {'place': {'description': 'A place.',
                                             'attributes': {'use': {'values': ['work', 'rest', 'sport'], 'multiple': True}}}}
        readings.define(self.index, 'people', PEOPLE | {'kinds': kinds}, author='Elena')
        monday, saturday = self.ref('journal/2024-01-15.md', 'Monday'), self.ref('journal/2024-02-03.md', 'Saturday')
        readings.record(self.index, 'people', {'facts': [
            {'kind': 'place', 'subject': 'the park', 'statement': 'Running is planned again.', 'attributes': {'use': 'sport'},
             'quotes': [{'ref': monday, 'quote': 'start running again'}]},
            {'kind': 'place', 'subject': 'the park', 'statement': 'A quiet day.', 'attributes': {'use': 'rest'},
             'quotes': [{'ref': saturday, 'quote': 'A quiet day.'}]},
            {'kind': 'place', 'subject': 'the office', 'statement': 'The budget is argued about.', 'attributes': {'use': 'work'},
             'quotes': [{'ref': monday, 'quote': 'about the budget'}]}]})
        data = readings.inventory(self.index, 'people', 'place', by='use')
        self.assertEqual({g['value']: g['subjects'] for g in data['groups']}, {'work': 1, 'rest': 1, 'sport': 1})
        self.assertEqual(data['conflicts'], [])
        with self.assertRaises(AtlasError):
            readings.record(self.index, 'people', {'facts': [{'kind': 'place', 'statement': 'x', 'attributes': {'use': 'party'},
                                                             'quotes': [{'ref': monday, 'quote': 'about the budget'}]}]})

    def test_a_period_counts_from_its_start_to_its_end(self):
        again = self.ref('journal/2025-03-10.md', 'Monday again')
        readings.record(self.index, 'people', {'facts': [{'kind': 'person', 'subject': 'Marco', 'statement': 'Years of work together.',
                                                         'time': '2019..2023', 'quotes': [{'ref': again, 'quote': 'the new role'}]}]})
        people = self.groups('person')
        self.assertEqual((people['Marco']['first'], people['Marco']['last']), ('2019', '2024-02-03'))
        ordered = readings.inventory(self.index, 'people', 'person', timeline=True)['groups']
        self.assertEqual([g['value'] for g in ordered], ['Marco', 'Sara'])

    def test_every_fact_of_a_kind_can_be_listed_with_its_number(self):
        data = readings.inventory(self.index, 'people', 'person', every=True)
        self.assertEqual([(r['id'], r['subject']) for r in data['rows']], [(1, 'Marco'), (2, 'Sara'), (3, 'Marco'), (4, 'Sara')])
        self.assertEqual(data['total'], 4)
        page = readings.inventory(self.index, 'people', 'person', every=True, limit=3, offset=3)
        self.assertEqual(([r['id'] for r in page['rows']], page['continua_offset']), ([4], None))
        self.assertIn('fact #3 person/Marco', overview.render(overview.inventory(self.index, 'people', 'person', every=True)))

    def test_the_overview_command_reaches_a_lens_like_a_facet(self):
        data = overview.inventory(self.index, 'people', 'person', by='gender')
        self.assertEqual({g['value']: g['subjects'] for g in data['groups']}, {'male': 1, 'female': 1})
        text = overview.render(data)
        self.assertIn('male: 1 subject', text)
        self.assertIn('6 of 6 passages', text)
        self.assertIn('interpretation', text)

    def test_the_map_of_the_collection_shows_what_was_read_and_concluded(self):
        lens = overview.summary(self.index, as_json=True)['readings']['lenses'][0]
        self.assertEqual((lens['name'], lens['reading']['read'], lens['reading']['passages'], lens['facts'], lens['subjects']),
                         ('people', 6, 6, 7, 4))
        self.assertIn('people', overview.summary(self.index))

    def test_a_counting_question_is_answered_from_the_readings(self):
        data = consult(self.index, 'how many people are male', as_json=True)
        hint = next(h for h in data['overview']['hints'] if h['facet'] == 'people')
        self.assertEqual((hint['key'], hint['value'], hint['subjects']), ('person', 'male', 1))
        self.assertTrue(hint['reading']['complete'])
        self.assertIn('overview people person --by gender', consult(self.index, 'how many people are male'))

    def test_readings_are_written_to_a_file_a_person_can_keep(self):
        data = json.loads((self.index / 'letture.json').read_text(encoding='utf-8'))
        self.assertEqual((data['schema'], len(data['lenses']), len(data['facts'])), ('synapse-kb-readings-1', 1, 7))
        self.assertIn('people', (self.index / 'letture.md').read_text(encoding='utf-8'))


class InsightTests(Journal):
    def setUp(self):
        super().setUp()
        self.read_everything()
        self.insight = {'lens': 'people', 'title': 'Money is avoided with Marco',
                        'statement': 'After the argument about the budget the writer keeps away from the subject of money with Marco.',
                        'supports': [1, 3], 'contradicts': [],
                        'counter_search': 'Searched "money", "budget", "Marco" in journal; read every person fact: no entry shows money discussed calmly.'}

    def test_an_insight_cites_facts_and_keeps_the_coverage_it_was_made_on(self):
        saved = readings.add_insight(self.index, self.insight, author='reader-1')
        item = readings.insights(self.index, saved['insight_id'])[0]
        self.assertEqual((item['status'], item['author'], item['reading_then']['read'], item['reading_then']['passages']),
                         ('proposed', 'reader-1', 6, 6))
        self.assertEqual([s['id'] for s in item['supports']], [1, 3])
        self.assertEqual(item['health'], {'supports': 2, 'supports_verified': 2, 'distinct_passages': 2, 'distinct_sources': 2,
                                          'first': '2024-01-15', 'last': '2024-02-03', 'unread_now': 0, 'current': True})
        self.assertEqual(events.read(self.index)['events'][-1]['kind'], 'insight_added')

    def test_counting_reading_and_concluding_use_no_network_and_leave_the_sources_alone(self):
        before = {p.relative_to(self.source): p.read_bytes() for p in self.source.rglob('*') if p.is_file()}
        with unittest.mock.patch('socket.socket.connect', side_effect=AssertionError('Network must not be used')):
            update(self.source, self.index, force=True)
            overview.summary(self.index)
            overview.inventory(self.index, 'fields', 'status', 'draft')
            overview.inventory(self.index, 'links', orphans=True)
            consult(self.index, 'how many people are named')
            readings.study(self.index, 'people')
            readings.record(self.index, 'people', {'read': [], 'facts': self.facts()[:1]}, author='reader-2')
            readings.inventory(self.index, 'people', 'person', by='gender')
            saved = readings.add_insight(self.index, self.insight, author='reader-1')
            readings.react(self.index, saved['insight_id'], 'partly', 'True for money, not for the rest.', 'Elena')
            readings.insights(self.index)
        after = {p.relative_to(self.source): p.read_bytes() for p in self.source.rglob('*') if p.is_file()}
        self.assertEqual(before, after)

    def test_an_insight_needs_enough_distinct_passages_and_a_search_for_the_contrary(self):
        for change, word in (({'supports': [1, 2]}, 'distinct passages'), ({'supports': [1, 99]}, '99'),
                             ({'counter_search': ''}, 'contrary'), ({'supports': []}, 'distinct passages'),
                             ({'lens': 'nolens'}, 'people'), ({'contradicts': [77]}, '77')):
            with self.subTest(change=change), self.assertRaises(AtlasError) as raised:
                readings.add_insight(self.index, self.insight | change, author='reader-1')
            self.assertIn(word, str(raised.exception))
        self.assertEqual(readings.insights(self.index), [])

    def test_an_insight_says_when_its_evidence_or_its_coverage_is_no_longer_what_it_was(self):
        ident = readings.add_insight(self.index, self.insight, author='reader-1')['insight_id']
        self.rewrite('journal/2024-01-15.md', 'Today I argued with Marco about the budget.', 'Today was calm.')
        health = readings.insights(self.index, ident)[0]['health']
        self.assertEqual((health['supports_verified'], health['unread_now'], health['current']), (1, 1, False))
        text = readings.render_insights(readings.insights(self.index))
        self.assertIn('NO LONGER CURRENT', text)
        self.assertIn('1 of 2 supporting facts', text)

    def test_the_text_form_shows_evidence_for_and_against_and_who_read(self):
        readings.record(self.index, 'people', {'facts': [{'kind': 'person', 'subject': 'Marco', 'statement': 'Marco apologised.',
                                                         'quotes': [{'ref': self.ref('journal/2024-02-03.md', 'Saturday'), 'quote': 'Marco apologised.'}]}]})
        readings.add_insight(self.index, self.insight | {'contradicts': [8]}, author='reader-1')
        text = readings.render_insights(readings.insights(self.index))
        for expected in ('Money is avoided with Marco', 'as read by reader-1', 'proposed', 'For (2 facts, 2 passages, 2 documents',
                         '"I argued with Marco about the budget"', 'Against (1 fact recorded)', '"Marco apologised."', 'Search for the contrary',
                         '6 of 6 passages', 'not a statement about the person'):
            self.assertIn(expected, text)

    def test_the_owner_answers_and_the_answer_stays_with_the_insight(self):
        ident = readings.add_insight(self.index, self.insight, author='reader-1')['insight_id']
        for verdict, author in (('maybe', 'Elena'), ('agree', ' ')):
            with self.assertRaises(AtlasError):
                readings.react(self.index, ident, verdict, 'text', author)
        readings.react(self.index, ident, 'partly', 'Only at work. At home we talk about money.', 'Elena')
        item = readings.insights(self.index, ident)[0]
        self.assertEqual(item['status'], 'contested')
        self.assertEqual([(r['verdict'], r['author'], r['text']) for r in item['reactions']],
                         [('partly', 'Elena', 'Only at work. At home we talk about money.')])
        readings.react(self.index, ident, 'agree', 'Yes, after reading the entries again.', 'Elena')
        self.assertEqual(readings.insights(self.index, ident)[0]['status'], 'confirmed')
        self.assertEqual(events.read(self.index)['events'][-1]['kind'], 'insight_reaction')
        readings.revoke_insight(self.index, ident, 'Elena')
        self.assertEqual(readings.insights(self.index), [])
        self.assertEqual(readings.insights(self.index, ident)[0]['status'], 'revoked')


class CommandTests(Journal):
    def test_study_record_overview_and_insight_from_the_command_line(self):
        status, out, err = self.cli('study')
        self.assertEqual(status, 0, err)
        self.assertIn('people', out)
        status, out, err = self.cli('studia', 'people', '--json')
        self.assertEqual(status, 0, err)
        batch = json.loads(out)
        reading = self.root / 'reading.json'
        reading.write_text(json.dumps({'read': [p['ref'] for p in batch['passages']], 'facts': self.facts()}), encoding='utf-8')
        status, out, err = self.cli('study', 'people', '--record', str(reading), '--author', 'reader-1', '--json')
        self.assertEqual(status, 0, err)
        self.assertEqual(json.loads(out)['facts_added'], 7)
        status, out, err = self.cli('panorama', 'people', 'person', '--per', 'gender')
        self.assertEqual(status, 0, err)
        self.assertIn('female: 1 subject', out)
        insight = self.root / 'insight.json'
        insight.write_text(json.dumps({'lens': 'people', 'title': 'Money', 'statement': 'Money is avoided with Marco.',
                                       'supports': [1, 3], 'counter_search': 'Searched money, budget and Marco in the journal.'}),
                           encoding='utf-8')
        status, out, err = self.cli('insight', '--add', str(insight), '--author', 'reader-1', '--json')
        self.assertEqual(status, 0, err)
        status, out, err = self.cli('sintesi', '1', '--react', 'Only at work.', '--verdict', 'partly', '--author', 'Elena', '--json')
        self.assertEqual(status, 0, err)
        status, out, err = self.cli('insight')
        self.assertEqual(status, 0, err)
        self.assertIn('contested', out)
        self.assertIn('Only at work.', out)

    def test_a_lens_is_defined_from_a_file_and_shown(self):
        file = self.root / 'lens.json'
        file.write_text(json.dumps({'purpose': 'Places.', 'kinds': {'place': {'description': 'A place.'}}}), encoding='utf-8')
        status, out, err = self.cli('study', 'places', '--define', str(file), '--author', 'Elena', '--json')
        self.assertEqual(status, 0, err)
        status, out, err = self.cli('study', 'places', '--show', '--json')
        self.assertEqual(json.loads(out)['definition']['kinds'], {'place': {'description': 'A place.'}})
        status, out, err = self.cli('study', 'nolens')
        self.assertEqual(status, 2)
        self.assertIn('places', err)

    def test_reading_while_another_process_reads(self):
        """Two readers record at the same time: both commit, nothing is lost."""
        batch = readings.study(self.index, 'people', as_json=True)
        files = []
        for number, facts in enumerate((self.facts()[:4], self.facts()[4:])):
            file = self.root / f'reading{number}.json'
            file.write_text(json.dumps({'read': [p['ref'] for p in batch['passages']], 'facts': facts}), encoding='utf-8')
            files.append(file)
        running = [subprocess.Popen([sys.executable, str(BASE / 'atlas.py'), 'study', 'people', '--record', str(file),
                                     '--author', f'reader-{n}', '--indice', str(self.index)],
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE) for n, file in enumerate(files)]
        for process in running:
            out, err = process.communicate(timeout=60)
            self.assertEqual(process.returncode, 0, err.decode(errors='replace'))
        self.assertEqual({k: v['facts'] for k, v in self.groups().items()}, {'person': 4, 'mood': 3})
        self.assertTrue(events.verify(self.index)['intact'])


class McpReadingTests(Journal):
    def setUp(self):
        super().setUp()
        self.process = subprocess.Popen([sys.executable, str(BASE / 'atlas.py'), 'serve', '--indice', str(self.index)],
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.addCleanup(self.stop)
        self.next_id = 0

    def stop(self):
        self.process.stdin.close()
        self.process.wait(timeout=10)
        self.process.stdout.close()
        self.process.stderr.close()

    def request(self, method, params=None):
        self.next_id += 1
        message = {'jsonrpc': '2.0', 'id': self.next_id, 'method': method, 'params': params or {}}
        self.process.stdin.write(json.dumps(message).encode() + b'\n')
        self.process.stdin.flush()
        line = self.process.stdout.readline()
        self.assertTrue(line, 'no answer from the server')
        return json.loads(line)

    def call(self, name, **arguments):
        return self.request('tools/call', {'name': name, 'arguments': arguments})['result']

    def test_the_server_offers_the_view_from_above_and_the_reading_loop(self):
        hello = self.request('initialize', {'protocolVersion': '2025-06-18'})['result']
        self.assertIn('overview', hello['instructions'])
        tools = {t['name']: t for t in self.request('tools/list')['result']['tools']}
        for name in ('overview', 'study', 'define_lens', 'record_reading', 'insights', 'add_insight', 'answer_insight'):
            self.assertIn(name, tools)
        self.assertTrue(tools['overview']['annotations']['readOnlyHint'])
        self.assertFalse(tools['record_reading']['annotations']['readOnlyHint'])
        counted = self.call('overview', facet='fields', key='status')['structuredContent']
        self.assertEqual({g['value']: g['documents'] for g in counted['groups']}, {'draft': 3, 'stable': 1, 'verified': 1})
        self.assertEqual(self.call('overview')['structuredContent']['collection']['sources'], 10)
        self.assertEqual(len(self.call('overview', facet='links', orphans=True)['structuredContent']['rows']), 5)

    def test_a_reading_is_made_and_concluded_through_the_server(self):
        batch = self.call('study', lens='people')['structuredContent']
        self.assertEqual(len(batch['passages']), 6)
        saved = self.call('record_reading', lens='people', read=[p['ref'] for p in batch['passages']], facts=self.facts(),
                          author='agent-7')
        self.assertFalse(saved['isError'], saved['content'][0]['text'])
        self.assertEqual(saved['structuredContent']['facts_added'], 7)
        self.assertEqual(events.read(self.index)['events'][-1]['actor'], 'agent-7')
        wrong = self.call('record_reading', lens='people', facts=[{'kind': 'person', 'statement': 'x',
                                                                   'quotes': [{'ref': batch['passages'][1]['ref'], 'quote': 'never written'}]}])
        self.assertTrue(wrong['isError'])
        self.assertIn('not found', wrong['content'][0]['text'])
        by_gender = self.call('overview', facet='people', key='person', by='gender')['structuredContent']
        self.assertEqual({g['value']: g['subjects'] for g in by_gender['groups']}, {'male': 1, 'female': 1})
        added = self.call('add_insight', lens='people', title='Money', statement='Money is avoided with Marco.', supports=[1, 3],
                          counter_search='Searched money, budget and Marco in the journal.', author='agent-7')
        self.assertFalse(added['isError'], added['content'][0]['text'])
        answered = self.call('answer_insight', id=1, verdict='partly', text='- only at work', author='Elena')
        self.assertFalse(answered['isError'], answered['content'][0]['text'])
        listed = self.call('insights')['structuredContent']['records']
        self.assertEqual((listed[0]['status'], listed[0]['reactions'][0]['text']), ('contested', '- only at work'))
        places = self.call('define_lens', lens='places', definition={'purpose': 'Places.', 'kinds': {'place': {}}}, author='Elena')
        self.assertFalse(places['isError'], places['content'][0]['text'])
        self.assertEqual([l['name'] for l in self.call('study')['structuredContent']['records']], ['people', 'places'])


if __name__ == '__main__':
    unittest.main()
