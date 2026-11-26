"""Deterministic retrieval checks, not an LLM answer-quality benchmark."""
import json
from pathlib import Path
import sys
import tempfile
import time

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE))
from atlas_core import bridges, calibrate, overview, readings, roles, tables, telemetry
from atlas_core.cli import update
from atlas_core.client import SynapseClient
from atlas_core.common import AtlasError
from atlas_core.consult import consult
from atlas_core.index import connect, reference
from atlas_core.memory import related, add_note, revoke
from atlas_core.workspace import init_workspace, load_workspace


def evaluate():
    start = time.perf_counter()
    with tempfile.TemporaryDirectory(prefix='synapse_evaluation_') as temp:
        work = init_workspace(Path(temp) / 'workspace', demo=True)
        work, source, _ = load_workspace(work)
        index = work / '_atlas'
        built = update(source, index)
        cases = [
            ('orion_exception', 'manuals/orion.md', 'Orion return window',
             'updates/orion-exceptions.md', 'Orion return window exception'),
            ('aurora_prerequisite', 'manuals/aurora.md', 'Aurora archive export',
             'updates/aurora-conditions.md', 'Aurora archive export prerequisite'),
        ]
        results = []
        with connect(index) as db:
            rows = db.execute('SELECT n.id,n.crumbs,s.path FROM nodes n JOIN sources s ON s.id=n.sid WHERE n.kind="passage"').fetchall()
            def ref(path, title):
                return next(reference(db, r['id']) for r in rows if r['path'] == path and json.loads(r['crumbs'])[-1:] == [title])
            refs = [(name, ref(src, heading), ref(dst, target)) for name, src, heading, dst, target in cases]
        for name, src, dst in refs:
            data = related(index, [src], limit=6)
            found = any(i.get('target_ref') == dst for i in data['items'])
            results.append({'case': name, 'expected_target_in_top_6': found})
        note = add_note(index, 'Orion return window: distinguish account category.', 'Orion return window')
        visible = any(i.get('note_id') == note['note_id'] and i['type'] == 'note'
                      for i in related(index, [refs[0][1]])['items'])
        revoke(index, note['note_id'])
        removed = not any(i.get('note_id') == note['note_id'] and i['type'] == 'note'
                          for i in related(index, [refs[0][1]])['items'])
        # A question about the whole collection has no passage that answers it: it must get a count
        # with the rows behind it, each read back from the text and compared with its hash.
        asked = consult(index, 'how many products have exceptions', as_json=True)['overview'] or {'hints': []}
        hint = next((h for h in asked['hints'] if h['facet'] == 'relations'), None)
        rows = overview.inventory(index, 'relations', 'exception')
        counted = (hint is not None and hint['rows'] == rows['total'] == 2 and rows['completeness']['complete']
                   and all(r['verified'] for r in rows['rows']))
        # A reading through a lens: a fact needs words that are in its passage, and the count says how much was read.
        readings.define(index, 'rules', {'purpose': 'Rules and what limits them.', 'scope': ['updates'], 'min_support': 1,
                                         'kinds': {'limit': {'attributes': {'product': ['Orion', 'Aurora']}}}})
        batch = readings.study(index, 'rules', as_json=True)
        engraved = next(p for p in batch['passages'] if 'custom-engraved' in p['text'])
        fact = {'kind': 'limit', 'subject': 'engraved equipment', 'statement': 'Engraved equipment is outside the return window.',
                'attributes': {'product': 'Orion'}, 'quotes': [{'ref': engraved['ref'], 'quote': 'Except for custom-engraved equipment'}]}
        try:
            readings.record(index, 'rules', {'facts': [fact | {'quotes': [{'ref': engraved['ref'], 'quote': 'Except for engraved rings'}]}]})
            refused = False
        except AtlasError:
            refused = True
        readings.record(index, 'rules', {'read': [p['ref'] for p in batch['passages']], 'facts': [fact]})
        by_product = readings.inventory(index, 'rules', 'limit', by='product')
        read = (refused and by_product['reading']['complete'] and
                [(g['value'], g['subjects']) for g in by_product['groups']] == [('Orion', 1)])
        # v0.5 smoke checks: roles isolation, lexical bridge, inert flag + calibrate, and in-process SynapseClient
        roles.init_role(index, 'external_demo', preset='external', exclude=['updates/**'], author='DemoOwner')
        client_ext = SynapseClient(work, role='external_demo')
        ext_res = client_ext.consult('Orion return window')
        role_isolated = not any('updates/' in str(it) for it in (ext_res.get('related') or {}).get('items', []))
        bridges.add_bridge(index, 'engrave refund', 'terms', 'custom-engraved', status='confirmed', author='DemoOwner')
        br_res = consult(index, 'engrave refund', as_json=True)
        bridge_hit = any(p.get('via') == 'bridge #1' for p in br_res['passages'])
        flag_res = client_ext.flag('missing warranty card for test@example.com', reason='missing_info')
        cal_res = calibrate.inspect(index)
        v05_ok = (
            role_isolated and bridge_hit
            and flag_res['trust'] == 'untrusted_external'
            and '[EMAIL]' in flag_res['topic']
            and cal_res['stats']['open_queue_items'] >= 1
        )
        return {'kind': 'synthetic retrieval smoke test', 'llm_calls': 0,
                'sources': built['fonti'], 'passages': built['passaggi'],
                'heuristic_edges': built['dependencies']['edges_total'], 'cases': results,
                'automatic_note_visible': visible, 'revocation_effective': removed,
                'counting_question_gets_a_verified_count': counted,
                'reading_refuses_words_not_in_the_passage_and_reports_coverage': read,
                'v05_roles_bridges_flag_calibrate_client': v05_ok,
                'seconds': round(time.perf_counter() - start, 3),
                'passed': all(r['expected_target_in_top_6'] for r in results) and visible and removed and counted and read and v05_ok,
                'does_not_measure': ['answer correctness', 'precision on unseen corpora', 'real agent adherence',
                                     'latency at scale', 'whether a reader extracts the right facts']}


if __name__ == '__main__':
    result = evaluate()
    print(json.dumps(result, indent=2))
    raise SystemExit(0 if result['passed'] else 1)
