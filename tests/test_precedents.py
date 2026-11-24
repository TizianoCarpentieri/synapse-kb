import io
import json
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from atlas_core import cli, events, memory, precedents, view
from atlas_core.common import AtlasError
from atlas_core.mcp_server import Server


class PrecedentTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.source = self.root / 'docs'
        self.source.mkdir()
        self.index = self.root / 'index'
        self.weight = self.source / 'peso.md'
        self.weight.write_text('# Peso\n\nFino a 4 kg per i convenzionati. Salvo il sabato.', encoding='utf-8')
        cli.update(self.source, self.index)
        self.ref = view.find(self.index, 'convenzionati', as_json=True)['risultati'][0]['ref']

    def test_precedent_keeps_case_scope_and_current_source_checks(self):
        example = {'speaker': 'Ada', 'words': 'Guarda insieme peso e cliente per questa pratica.',
                   'statement': 'Controllare peso e cliente.', 'case_id': 'X', 'session': '1',
                   'dimensions': {'cliente': 'PA'}}
        with self.assertRaises(AtlasError):
            memory.add_note(self.index, json.dumps(example), 'X', [self.ref],
                            author='reader', kind='precedente', status='confirmed')
        ident = memory.add_note(self.index, json.dumps(example), 'X', [self.ref],
                                author='reader', kind='precedente')['note_id']
        case = {'case_id': 'X', 'dimensions': {'cliente': 'PA'}}
        mcp = Server(self.index).call('tools/call', {'name': 'compare_precedent', 'arguments': {'id': ident, **case}})
        self.assertFalse(mcp['isError'])
        self.assertEqual(mcp['structuredContent'], precedents.compare(self.index, ident, case))
        for name in ('agent', ' AgEnT ', ' '):
            with self.subTest(name=name), self.assertRaises(AtlasError):
                precedents.compare(self.index, ident, case, name)
        reuse = precedents.compare(self.index, ident, case, ' Ada ')
        self.assertEqual((reuse['state'], reuse['confirmed_by']), ('within_recorded_scope', 'Ada'))
        event = events.read(self.index)['events'][-1]
        self.assertEqual((event['kind'], event['actor']), ('precedent_reuse_confirmed', 'Ada'))
        other = case | {'case_id': 'Y'}
        self.assertEqual(precedents.compare(self.index, ident, other)['state'], 'outside_recorded_scope')
        self.assertEqual(precedents.compare(self.index, ident, case | {'dimensions': {}})['state'], 'missing_dimensions')
        with self.assertRaises(AtlasError):
            precedents.compare(self.index, ident, other, 'Ada')
        self.weight.write_text('# Peso\n\nFino a 8 kg per i convenzionati.', encoding='utf-8')
        self.assertEqual(precedents.compare(self.index, ident, case)['state'], 'review_sources')
        cli.update(self.source, self.index)
        self.assertEqual(precedents.compare(self.index, ident, case)['state'], 'review_sources')
        memory.revoke(self.index, ident)
        self.assertEqual(precedents.compare(self.index, ident, case)['state'], 'inactive')

    def test_precedent_cli_record_and_conditional_scope(self):
        rec_file = self.root / 'prec.json'
        rec_file.write_text(json.dumps({
            'speaker': 'Ada',
            'words': 'Vale per tutte le pratiche PA.',
            'statement': 'Verificare convenzione e peso.',
            'case_id': 'X',
            'session': '1',
            'dimensions': {'cliente': 'PA'},
            'scope': 'conditions',
            'scope_words': 'Applicalo a tutte le pratiche di clienti PA.',
        }), encoding='utf-8')
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli.main(['precedent', '--record', str(rec_file), '--sources', self.ref,
                             '--author', 'reader', '--index', str(self.index)])
        self.assertEqual(code, 0)
        ident = json.loads(buf.getvalue())['note_id']
        case_file = self.root / 'case.json'
        case_file.write_text(json.dumps({'case_id': 'Y', 'dimensions': {'cliente': 'PA'}}), encoding='utf-8')
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli.main(['precedent', str(ident), '--case', str(case_file), '--index', str(self.index)])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(buf.getvalue())['state'], 'within_recorded_scope')
