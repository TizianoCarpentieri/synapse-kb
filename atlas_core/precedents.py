"""Case-specific observations recorded in the existing, revocable note ledger."""
from __future__ import annotations

import json

from . import events, memory
from .common import AtlasError
from .index import connect
from .view import check_source


def dimensions(obj):
    if not isinstance(obj, dict) or len(obj) > 32 or any(
            not isinstance(k, str) or not k.strip() or not isinstance(v, str) or not v.strip()
            or len(k) > 100 or len(v) > 400 for k, v in obj.items()):
        raise AtlasError('dimensions must map named dimensions to nonempty text values.')
    return obj


def validate(data):
    required = {'speaker', 'words', 'case_id', 'session', 'statement', 'dimensions'}
    if not isinstance(data, dict) or not required <= data.keys() or data.keys() - (required | {'scope', 'scope_words'}):
        raise AtlasError('A precedent needs speaker, words, case_id, session, statement and dimensions.')
    if any(not isinstance(data[k], str) or not data[k].strip() for k in required - {'dimensions'}):
        raise AtlasError('speaker, words, case_id, session and statement must be nonempty text.')
    dims = dimensions(data['dimensions'])
    scope = data.get('scope', 'case')
    if scope not in ('case', 'conditions', 'always') or (scope == 'conditions' and not dims):
        raise AtlasError('Choose case, conditions (with dimensions), or always.')
    if scope != 'case' and (not isinstance(data.get('scope_words'), str) or not data['scope_words'].strip()):
        raise AtlasError('A broader scope needs the words in which the person granted it (scope_words).')
    return data


def compare(index, ident, case, confirmer=None, role=None):
    if role is not None and role.is_readonly and confirmer is not None:
        raise AtlasError('Operation not permitted for readonly role: ' + role.name)
    if not isinstance(case, dict) or set(case) != {'case_id', 'dimensions'} or not isinstance(case['case_id'], str) or not case['case_id'].strip():
        raise AtlasError('The current case needs case_id and dimensions.')
    current = dimensions(case['dimensions'])
    found = memory.notes(index, ident, role=role)
    if not found:
        raise AtlasError('Not found: ' + str(ident) if role else 'Note not found: ' + str(ident))
    note = found[0]
    if note['kind'] != 'precedente':
        raise AtlasError('This note is not a precedent.')
    data = validate(json.loads(note['body']))
    scope = data.get('scope', 'case')
    comparison = {axis: ('unknown' if axis not in current else 'equal' if current[axis] == value else 'different')
                  for axis, value in data['dimensions'].items()}
    same_case = data['case_id'] == case['case_id']
    state = 'within_recorded_scope'
    if not note['active']:
        state = 'inactive'
    elif note['stale_bindings']:
        state = 'review_sources'
    else:
        with connect(index) as db:
            for anchor in note['explicit_refs']['sources']:
                row = db.execute('SELECT id FROM sources WHERE path=?', (anchor['path'],)).fetchone()
                try:
                    if row is None:
                        raise AtlasError('Source missing')
                    check_source(db, index, row[0], verify=True)
                except (AtlasError, OSError):
                    state = 'review_sources'
                    break
        if state == 'within_recorded_scope' and scope != 'always':
            if (scope == 'case' and not same_case) or 'different' in comparison.values():
                state = 'outside_recorded_scope'
            elif 'unknown' in comparison.values():
                state = 'missing_dimensions'
    if confirmer is not None:
        confirmer = confirmer.strip()
        if state != 'within_recorded_scope' or not confirmer or confirmer.casefold() == 'agent':
            raise AtlasError('Reuse requires a named confirmation, current sources and a matching recorded scope.')
        with connect(index, write=True) as db:
            events.append(db, 'precedent_reuse_confirmed', {'note_id': ident, 'case': case}, confirmer)
    return {'note_id': ident, 'speaker': data['speaker'], 'words': data['words'], 'recorded_by': note['author'],
            'session': data['session'], 'date': note['created_at'], 'statement': data['statement'],
            'scope': scope, 'scope_words': data.get('scope_words'), 'source_case': data['case_id'],
            'same_case': same_case, 'dimensions': comparison, 'state': state, 'confirmed_by': confirmer}
