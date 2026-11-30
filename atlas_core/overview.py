"""The view from above: what the collection contains, counted, with what was not read.

A search starts from words and returns the places that hold them. Questions
such as "how many", "which ones", "all those that" and "what is missing" have
no such place: the answer is a property of the whole. `summary` is the map of
content; `inventory` lists one facet completely, each row with the bytes that
state it.

A count is only as good as the part of the collection it was counted on, so
every answer carries a completeness block: sources that could not be read,
sources read with gaps and sources changed since the index was built are named
next to the number.
"""
from __future__ import annotations

import hashlib
import json
import posixpath
import re
import sqlite3

from . import census, tables
from .common import ACCOUNTED_STATES, AtlasError, EXTRACTED_STATES, clean, query_words, safe_child, sha_file
from .index import connect, get_root, meta, reference
from .view import read_bytes, resolve

FACETS = {'fields': 'field', 'campi': 'field', 'links': 'link', 'collegamenti': 'link',
          'dates': 'date', 'date': 'date', 'names': 'name', 'nomi': 'name',
          'relations': 'cue', 'relazioni': 'cue', 'sources': 'source', 'fonti': 'source'}
RELATIONS = {'eccezione': 'exception', 'eccezioni': 'exception', 'exceptions': 'exception',
             'prerequisito': 'precondition', 'prerequisiti': 'precondition', 'preconditions': 'precondition',
             'condizione': 'condition', 'condizioni': 'condition', 'conditions': 'condition',
             'ambito': 'scope', 'sostituzione': 'supersedes', 'sostituzioni': 'supersedes'}
METHOD = {
    'field': 'Exact count of metadata fields written in document front matter and of inline #tags.',
    'link': 'Exact count of links written in the text. A link is resolved when it names exactly one indexed file.',
    'date': 'Exact count of date expressions written in the text (English and Italian month names; 03/02/2024 is read day-first).',
    'name': 'Count of capitalised terms. Candidates, not verified people or things: listed when at least a quarter '
            'of their occurrences are inside a sentence (--all lists every capitalised term).',
    'cue': 'Count of sentences matching a relation pattern. Candidates to verify, not established exceptions or conditions.',
    'source': 'Sources of the collection as indexed.',
}
GAP_SIGNS = ('senza testo', 'non estratt', 'revisioni')
# A word that opens a sentence is capitalised whatever it is. A term is listed as a name
# when at least a quarter of its occurrences are inside a sentence; on the corpora examined
# ordinary words written with a capital in titles and lists stayed below a fifth.
NAME_RULE = 'HAVING sum(c.mid)>=1 AND sum(c.mid)*4>=sum(c.num)'
FRESHNESS_LIMIT = 5000
STRONG = re.compile(r"\b(?:how many|how much|how often|number of|count(?:s|ing)?|list(?: all)?|enumerate|"
                    r"quant[ie]|quanto|quanta|numero di|conta\w*|elenc\w+|in tutto|complessiv\w+|total[ei]?)\b", re.I)
WEAK = re.compile(r"\b(?:all|every|each|which|never|always|missing|absent|without|most|"
                  r"tutt[ie]|ogni|quali|mai|sempre|manca\w*|assent\w*|senza|nessun\w*)\b", re.I)


def _census(db):
    if (not db.execute("SELECT 1 FROM sqlite_master WHERE name='census'").fetchone()
            or meta(db, 'census') != census.VERSION):
        raise AtlasError('This index does not hold the data the overview counts on. Run update (sources are not read again).')


def _like(path):
    return path.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_') + '/%'


def scope_of(db, selector, role=None):
    """A folder, a document or a section as an SQL restriction on sources `s` and census rows `c`."""
    selector = selector or 'root'
    node = resolve(db, selector, role=role)
    if node['sid'] is not None:
        path = db.execute('SELECT path FROM sources WHERE id=?', (node['sid'],)).fetchone()[0]
        if node['kind'] in ('document', 'unavailable'):
            base = {'label': path, 'where': 's.id=?', 'params': [node['sid']], 'span': None,
                    'folder': posixpath.dirname(path), 'path': path}
        else:
            base = {'label': f"{path} · {reference(db, node['id'])}", 'where': 's.id=?', 'params': [node['sid']],
                    'span': (node['start'], node['end']), 'folder': posixpath.dirname(path), 'path': path}
    else:
        row = db.execute('SELECT path FROM dirs WHERE node=?', (node['id'],)).fetchone()
        if row is None:
            raise AtlasError('Scope must be a folder, a document or a section: ' + str(selector))
        if row[0] == '.':
            base = {'label': 'whole collection', 'where': '1', 'params': [], 'span': None, 'folder': '', 'path': ''}
        else:
            base = {'label': row[0] + '/', 'where': "s.path LIKE ? ESCAPE '\\'", 'params': [_like(row[0])],
                    'span': None, 'folder': row[0], 'path': row[0]}
    if role is not None:
        vis_sql, vis_params = role.visible_sql(db, 's')
        base['where'] = f"({base['where']}) AND ({vis_sql})"
        base['params'] = [*base['params'], *vis_params]
        base['vis_sids'] = role.visible_sids(db)
    else:
        base['vis_sids'] = None
    return base


def _rows_where(scope):
    """Restriction for census rows, including the byte span of a section scope."""
    if scope['span'] is None:
        return scope['where'], list(scope['params'])
    return scope['where'] + ' AND c.start>=? AND c.start<?', [*scope['params'], *scope['span']]


def completeness(db, index, scope):
    """What the counts were counted on, and what they could not see."""
    rows = db.execute('SELECT s.id,s.path,s.status,s.warnings,s.size,s.mtime,s.sha FROM sources s '
                      f"WHERE {scope['where']} ORDER BY s.path", scope['params']).fetchall()
    unread = [r['path'] for r in rows if r['status'] not in ACCOUNTED_STATES]
    tabular_sources = [r['path'] for r in rows if r['status'] == 'tabular']
    skipped_twins = [r['path'] for r in rows if r['status'] == 'skipped_twin']
    gaps = [r['path'] for r in rows if r['status'] == 'ok' and any(sign in r['warnings'] for sign in GAP_SIGNS)]
    changed, checked = [], len(rows) <= FRESHNESS_LIMIT
    if checked:
        root = get_root(db, index)
        for row in rows:
            try:
                path = safe_child(root, row['path'])
                stat = path.stat()
                if (stat.st_size != row['size'] or stat.st_mtime_ns != row['mtime']) and sha_file(path) != row['sha']:
                    changed.append(row['path'])
            except (OSError, AtlasError):
                changed.append(row['path'])
    passages = db.execute("SELECT count(*) FROM nodes n JOIN sources s ON s.id=n.sid WHERE n.kind='passage' AND "
                          + scope['where'], scope['params']).fetchone()[0]
    read_count = sum(1 for r in rows if r['status'] in EXTRACTED_STATES)
    result = {'scope': scope['label'], 'edition': meta(db, 'edition'), 'built': meta(db, 'built'),
              'sources': len(rows), 'read': read_count, 'passages': passages,
              'tabular_sources': tabular_sources, 'skipped_twins': skipped_twins,
              'not_extracted': unread, 'with_gaps': gaps, 'changed_since_index': changed, 'freshness_checked': checked,
              'complete': not (unread or gaps or changed) and checked}
    concise = bool(scope.get('concise_statement'))
    path_limit = 6 if scope.get('compact_coverage') else None
    result['statement'] = _statement(result, concise=concise, path_limit=path_limit)
    if scope.get('compact_coverage'):
        fields = ('tabular_sources', 'skipped_twins', 'not_extracted', 'with_gaps', 'changed_since_index')
        result['path_counts'] = {key: len(result[key]) for key in fields}
        for key in fields:
            result[key] = result[key][:6]
        if any(total > 6 for total in result['path_counts'].values()):
            result['more_paths'] = 'overview --full --json (use the same scope)'
    return result


def _some(paths, limit=6):
    if limit is None or len(paths) <= limit:
        return ', '.join(paths)
    return ', '.join(paths[:limit]) + f' (+{len(paths) - limit} more)'


def _statement(c, concise=False, path_limit=6):
    if concise:
        if c['complete']:
            extra_parts = []
            if c.get('tabular_sources'):
                extra_parts.append(f"{len(c['tabular_sources'])} tabular in tables.sqlite")
            if c.get('skipped_twins'):
                extra_parts.append(f"{len(c['skipped_twins'])} skipped twins")
            extra = (' (' + ', '.join(extra_parts) + ')') if extra_parts else ''
            return (f"Counted on all {c['sources']} sources in scope ({c['passages']} passages){extra}; "
                    'none changed since index.')
        notes = []
        if c['not_extracted']:
            notes.append(f"{len(c['not_extracted'])} not read")
        if c['with_gaps']:
            notes.append(f"{len(c['with_gaps'])} with gaps")
        if c['changed_since_index']:
            notes.append(f"{len(c['changed_since_index'])} changed since index (run update)")
        if not c['freshness_checked']:
            notes.append('freshness not checked (run update --verifica)')
        if c.get('tabular_sources'):
            notes.append(f"{len(c['tabular_sources'])} tabular")
        if c.get('skipped_twins'):
            notes.append(f"{len(c['skipped_twins'])} skipped twins")
        has_lists = bool(c['not_extracted'] or c['with_gaps'] or c['changed_since_index']
                         or c.get('tabular_sources') or c.get('skipped_twins'))
        suffix = ' Use --full for paths.' if has_lists else ''
        return f"Counted on {c['read']} of {c['sources']} sources ({c['passages']} passages); " + ', '.join(notes) + '.' + suffix
    extra = ''
    if c.get('tabular_sources'):
        extra += f" Tabular sources in tables.sqlite ({len(c['tabular_sources'])}): {_some(c['tabular_sources'], path_limit)}."
    if c.get('skipped_twins'):
        extra += f" Skipped duplicate twins ({len(c['skipped_twins'])}): {_some(c['skipped_twins'], path_limit)}."
    if c['complete']:
        return (f"Counted on all {c['sources']} sources in scope ({c['passages']} passages); "
                f"none changed since the index was built. Files added after the last update are not included.{extra}")
    parts = [f"Counted on {c['read']} of {c['sources']} sources ({c['passages']} passages)."]
    if c['not_extracted']:
        parts.append('NOT READ: ' + _some(c['not_extracted'], path_limit) + '.')
    if c['with_gaps']:
        parts.append('Read with gaps (pages without text, unread parts, tracked changes): ' + _some(c['with_gaps'], path_limit) + '.')
    if c['changed_since_index']:
        parts.append('CHANGED SINCE THE INDEX, counts describe the earlier text: ' + _some(c['changed_since_index'], path_limit) + '. Run update.')
    if not c['freshness_checked']:
        parts.append('Sources were not compared with the index (too many for one call): run update --verifica.')
    return ' '.join(parts) + ' The counts below do not cover what is listed here.' + extra


def _listing(db, index, where, params, limit, offset, extend=None):
    """Census rows as records that can be checked: reference, path, line, bytes and hash."""
    if not 1 <= limit <= 1000 or offset < 0:
        raise AtlasError('--limit must be 1–1000 and --offset non-negative.')
    total = db.execute(f'SELECT count(*) FROM census c JOIN sources s ON s.id=c.sid WHERE {where}', params).fetchone()[0]
    rows = db.execute('SELECT c.*,s.path FROM census c JOIN sources s ON s.id=c.sid '
                      f'WHERE {where} ORDER BY s.path,c.start,c.id LIMIT ? OFFSET ?', [*params, limit, offset]).fetchall()
    records, sources = [], {}
    for row in rows:
        if row['sid'] not in sources:
            sources[row['sid']] = db.execute('SELECT * FROM sources WHERE id=?', (row['sid'],)).fetchone()
        node = db.execute('SELECT start,line FROM nodes WHERE id=?', (row['node'],)).fetchone()
        record = {'ref': reference(db, row['node']), 'path': row['path'], 'line': node['line'] if node else None,
                  'bytes': [row['start'], row['end']], 'sha256': None, 'verified': None, 'text': ''}
        if node is not None and row['end'] > row['start']:
            try:
                first = min(node['start'], row['start'])
                raw = read_bytes(db, index, sources[row['sid']], first, row['end'])
                stated = raw[row['start'] - first:]
                record.update(line=node['line'] + raw[:row['start'] - first].count(b'\n'),
                              sha256=hashlib.sha256(stated).hexdigest(), verified=census.digest(stated) == row['digest'],
                              text=clean(stated.decode('utf-8', errors='replace'), 400))
            except AtlasError as exc:
                record.update(verified=False, text='[' + str(exc) + ']')
        if extend:
            extend(row, record)
        records.append(record)
    cursor = offset + len(records)
    return records, total, cursor if cursor < total else None


def _result(db, index, facet, scope, **values):
    result = {'facet': facet, 'scope': scope['label'], 'method': METHOD[FACETS[facet]]} | values
    if not scope.get('aggregates_only'):
        result['completeness'] = completeness(db, index, scope)
    return result


def _fields(db, index, scope, key, value, limit, offset):
    where, params = _rows_where(scope)
    where = "c.facet='field' AND " + where
    if key is None:
        groups = [dict(r) for r in db.execute(
            'SELECT c.key value,count(DISTINCT c.sid) documents,count(*) rows,count(DISTINCT c.value) distinct_values '
            f'FROM census c JOIN sources s ON s.id=c.sid WHERE {where} GROUP BY c.key ORDER BY documents DESC,c.key', params)]
        return _result(db, index, 'fields', scope, key=None, value=None, groups=groups, total=len(groups))
    if not db.execute(f'SELECT 1 FROM census c JOIN sources s ON s.id=c.sid WHERE {where} AND c.key=? LIMIT 1', [*params, key]).fetchone():
        same = db.execute(f'SELECT c.key FROM census c JOIN sources s ON s.id=c.sid WHERE {where} AND lower(c.key)=? LIMIT 1',
                          [*params, key.lower()]).fetchone()
        key = same[0] if same else key
    if value is None:
        groups = [dict(r) for r in db.execute(
            'SELECT c.value value,count(DISTINCT c.sid) documents,count(*) rows '
            f'FROM census c JOIN sources s ON s.id=c.sid WHERE {where} AND c.key=? GROUP BY c.value '
            'ORDER BY documents DESC,c.value LIMIT ? OFFSET ?', [*params, key, limit, offset])]
        distinct = db.execute(f'SELECT count(DISTINCT c.value) FROM census c JOIN sources s ON s.id=c.sid WHERE {where} AND c.key=?',
                              [*params, key]).fetchone()[0]
        # Documents that were read and do not state the field: what is absent is also an answer.
        missing = [r[0] for r in db.execute(
            f"SELECT s.path FROM sources s WHERE {scope['where']} AND s.status IN ('ok','vuoto') AND s.id NOT IN "
            "(SELECT sid FROM census WHERE facet='field' AND key=?) ORDER BY s.path", [*scope['params'], key])]
        cursor = offset + len(groups)
        return _result(db, index, 'fields', scope, key=key, value=None, groups=groups, total=distinct,
                       continua_offset=cursor if cursor < distinct else None,
                       missing={'documents': len(missing), 'paths': missing[:200]})
    rows, total, cursor = _listing(db, index, where + ' AND c.key=? AND c.value=?', [*params, key, value], limit, offset)
    documents = len({r['path'] for r in rows}) if cursor is None and not offset else db.execute(
        f'SELECT count(DISTINCT c.sid) FROM census c JOIN sources s ON s.id=c.sid WHERE {where} AND c.key=? AND c.value=?',
        [*params, key, value]).fetchone()[0]
    return _result(db, index, 'fields', scope, key=key, value=value, rows=rows, total=total, documents=documents,
                   continua_offset=cursor)


def _link_record(db, vis_sids=None):
    paths = {}

    def extend(row, record):
        target = row['target']
        if vis_sids is not None and target is not None and target not in vis_sids:
            record.update(kind=row['key'], target=row['value'], state='missing', resolved=None, via=row['via'])
            return
        if target is not None and target not in paths:
            found = db.execute('SELECT path FROM sources WHERE id=?', (target,)).fetchone()
            paths[target] = found[0] if found else None
        record.update(kind=row['key'], target=row['value'], state=row['state'],
                      resolved=paths.get(target) if target is not None else None, via=row['via'])
    return extend


def _links(db, index, scope, limit, offset, orphans, broken, to, source, role=None):
    where, params = _rows_where(scope)
    where = "c.facet='link' AND " + where
    vis = scope.get('vis_sids')
    if orphans:
        # Read documents that no other visible document of the collection links to.
        if vis is not None:
            vis_list = sorted(vis)
            v_sql = f"sid IN ({','.join('?' for _ in vis_list)})" if vis_list else '0'
            found = db.execute(
                f"SELECT s.id,s.path FROM sources s WHERE {scope['where']} AND s.status IN ('ok','vuoto') AND s.id NOT IN "
                f"(SELECT target FROM census WHERE facet='link' AND target IS NOT NULL AND target<>sid AND {v_sql}) ORDER BY s.path",
                [*scope['params'], *vis_list]).fetchall()
        else:
            found = db.execute(
                f"SELECT s.id,s.path FROM sources s WHERE {scope['where']} AND s.status IN ('ok','vuoto') AND s.id NOT IN "
                "(SELECT target FROM census WHERE facet='link' AND target IS NOT NULL AND target<>sid) ORDER BY s.path",
                scope['params']).fetchall()
        rows = [{'path': r['path'], 'ref': reference(db, r['id'], 'd')} for r in found[offset:offset + limit]]
        cursor = offset + len(rows)
        return _result(db, index, 'links', scope, view='orphans', rows=rows, total=len(found),
                       continua_offset=cursor if cursor < len(found) else None)
    extend = _link_record(db, vis)
    if broken:
        if vis is not None:
            vis_list = sorted(vis)
            not_vis = f"c.target NOT IN ({','.join('?' for _ in vis_list)})" if vis_list else '1'
            rows, total, cursor = _listing(
                db, index, where + f" AND (c.state IN ('missing','ambiguous') OR (c.target IS NOT NULL AND {not_vis}))",
                [*params, *vis_list], limit, offset, extend)
        else:
            rows, total, cursor = _listing(db, index, where + " AND c.state IN ('missing','ambiguous')", params, limit, offset, extend)
        return _result(db, index, 'links', scope, view='broken', rows=rows, total=total, continua_offset=cursor)
    if to is not None or source is not None:
        selector = to if to is not None else source
        node = resolve(db, selector, role=role)
        if node['sid'] is None:
            raise AtlasError('Name one document: ' + str(selector))
        if to is not None:
            # Links from anywhere visible in the collection.
            if vis is not None:
                vis_list = sorted(vis)
                v_sql = f"c.sid IN ({','.join('?' for _ in vis_list)})" if vis_list else '0'
                rows, total, cursor = _listing(db, index, f"c.facet='link' AND c.target=? AND c.sid<>? AND {v_sql}",
                                               [node['sid'], node['sid'], *vis_list], limit, offset, extend)
            else:
                rows, total, cursor = _listing(db, index, "c.facet='link' AND c.target=? AND c.sid<>?", [node['sid'], node['sid']],
                                               limit, offset, extend)
            return _result(db, index, 'links', scope, view='to', rows=rows, total=total, continua_offset=cursor)
        rows, total, cursor = _listing(db, index, "c.facet='link' AND c.sid=?", [node['sid']], limit, offset, extend)
        return _result(db, index, 'links', scope, view='from', rows=rows, total=total, continua_offset=cursor)
    totals = {'links': 0, 'resolved': 0, 'missing': 0, 'ambiguous': 0, 'external': 0}
    state = 'c.state'
    state_params = []
    if vis is not None:
        state_params = sorted(vis)
        slots = ','.join('?' for _ in state_params)
        state = f"CASE WHEN c.target IS NOT NULL AND c.target NOT IN ({slots}) THEN 'missing' ELSE c.state END"
    for st, count in db.execute(f'SELECT {state},count(*) FROM census c JOIN sources s ON s.id=c.sid WHERE {where} GROUP BY 1',
                                [*state_params, *params]):
        totals['links'] += count
        if st in totals:
            totals[st] += count
    if vis is not None:
        vis_list = sorted(vis)
        v_sql = f"AND c.target IN ({','.join('?' for _ in vis_list)})" if vis_list else 'AND 0'
        groups = [dict(r) for r in db.execute(
            'SELECT t.path value,count(DISTINCT c.sid) documents,count(*) rows FROM census c JOIN sources s ON s.id=c.sid '
            f'JOIN sources t ON t.id=c.target WHERE {where} AND c.target<>c.sid {v_sql} GROUP BY c.target '
            'ORDER BY documents DESC,t.path LIMIT ? OFFSET ?', [*params, *vis_list, limit, offset])]
    else:
        groups = [dict(r) for r in db.execute(
            'SELECT t.path value,count(DISTINCT c.sid) documents,count(*) rows FROM census c JOIN sources s ON s.id=c.sid '
            f'JOIN sources t ON t.id=c.target WHERE {where} AND c.target<>c.sid GROUP BY c.target '
            'ORDER BY documents DESC,t.path LIMIT ? OFFSET ?', [*params, limit, offset])]
    return _result(db, index, 'links', scope, view='most cited', totals=totals, groups=groups, total=len(groups))


def _document_dates(db, scope):
    row = db.execute('SELECT count(*) n,min(c.value) first,max(c.value) last FROM census c JOIN sources s ON s.id=c.sid '
                     f"WHERE c.facet='docdate' AND {scope['where']}", scope['params']).fetchone()
    return {'documents': row['n'], 'first': row['first'], 'last': row['last']}


def _dates(db, index, scope, key, limit, offset, metadata):
    where, params = _rows_where(scope)
    where = "c.facet='date' AND " + ("c.via<>''" if metadata else "c.via=''") + ' AND ' + where
    if key is None:
        groups = [dict(r) for r in db.execute(
            'SELECT substr(c.value,1,4) value,count(DISTINCT c.sid) documents,count(*) rows '
            f'FROM census c JOIN sources s ON s.id=c.sid WHERE {where} GROUP BY substr(c.value,1,4) ORDER BY value', params)]
        return _result(db, index, 'dates', scope, key=None, metadata=metadata, groups=groups, total=len(groups),
                       document_dates=_document_dates(db, scope))
    if not re.fullmatch(r'\d{4}(?:-\d{2}(?:-\d{2})?)?', key):
        raise AtlasError('A date is YYYY, YYYY-MM or YYYY-MM-DD: ' + key)

    def extend(row, record):
        record.update(value=row['value'], precision=row['key'], via=row['via'])
    rows, total, cursor = _listing(db, index, where + ' AND (c.value=? OR c.value LIKE ?)', [*params, key, key + '-%'],
                                   limit, offset, extend)
    return _result(db, index, 'dates', scope, key=key, metadata=metadata, rows=rows, total=total, continua_offset=cursor)


def _name_groups(db, scope, limit, offset=0, every=False, values=None):
    where, params = _rows_where(scope)
    where = "c.facet='name' AND " + where
    if values is not None:
        where += ' AND c.value IN (' + ','.join('?' for _ in values) + ')'
        params = [*params, *values]
    return [dict(r) for r in db.execute(
        'SELECT c.value value,count(DISTINCT c.sid) documents,count(*) passages,sum(c.num) occurrences,'
        'sum(c.mid) inside_sentences,min(d.value) first,max(d.value) last FROM census c JOIN sources s ON s.id=c.sid '
        "LEFT JOIN census d ON d.sid=c.sid AND d.facet='docdate' "
        f'WHERE {where} GROUP BY c.value ' + ('' if every else NAME_RULE + ' ')
        + 'ORDER BY documents DESC,passages DESC,c.value LIMIT ? OFFSET ?', [*params, limit, offset])]


def _names(db, index, scope, key, limit, offset, every):
    where, params = _rows_where(scope)
    where = "c.facet='name' AND " + where
    if key is None:
        groups = _name_groups(db, scope, limit, offset, every)
        total = db.execute('SELECT count(*) FROM (SELECT 1 FROM census c JOIN sources s ON s.id=c.sid '
                           f"WHERE {where} GROUP BY c.value {'' if every else NAME_RULE})", params).fetchone()[0]
        cursor = offset + len(groups)
        return _result(db, index, 'names', scope, key=None, groups=groups, total=total,
                       continua_offset=cursor if cursor < total else None)

    def extend(row, record):
        record.update(occurrences=row['num'], inside_sentences=row['mid'])
    rows, total, cursor = _listing(db, index, where + ' AND c.value=?', [*params, key], limit, offset, extend)
    if not total:
        rows, total, cursor = _listing(db, index, where + ' AND lower(c.value)=?', [*params, key.lower()], limit, offset, extend)
    return _result(db, index, 'names', scope, key=key, rows=rows, total=total, continua_offset=cursor,
                   groups=_name_groups(db, scope, 1, 0, True, [rows[0]['text']] if rows else [key]))


def _relations(db, index, scope, key, limit, offset):
    where, params = _rows_where(scope)
    where = "c.facet='cue' AND " + where
    if key is None:
        groups = [dict(r) for r in db.execute(
            f'SELECT c.key value,count(DISTINCT c.sid) documents,count(*) rows FROM census c JOIN sources s ON s.id=c.sid '
            f'WHERE {where} GROUP BY c.key ORDER BY rows DESC,c.key', params)]
        return _result(db, index, 'relations', scope, key=None, groups=groups, total=len(groups))
    key = RELATIONS.get(key.casefold(), key.casefold())

    def extend(row, record):
        record.update(relation=row['key'], cue=row['value'])
    rows, total, cursor = _listing(db, index, where + ' AND c.key=?', [*params, key], limit, offset, extend)
    return _result(db, index, 'relations', scope, key=key, rows=rows, total=total, continua_offset=cursor)


def _folder_of(path, base):
    """The folder directly under the scope that holds a path; '' for files at the top."""
    rest = path[len(base) + 1:] if base and path.startswith(base + '/') else path
    return (base + '/' if base else '') + rest.split('/', 1)[0] if '/' in rest else base


def _sources(db, index, scope, key, limit, offset):
    rows = db.execute(f"SELECT s.id,s.path,s.status,s.words,s.kind FROM sources s WHERE {scope['where']} ORDER BY s.path",
                      scope['params']).fetchall()
    if key is None:
        folders = {}
        for row in rows:
            entry = folders.setdefault(_folder_of(row['path'], scope['folder']), {'documents': 0, 'words': 0, 'not_extracted': 0, 'tabular': 0})
            entry['documents'] += 1
            entry['words'] += row['words'] or 0
            entry['not_extracted'] += row['status'] not in ACCOUNTED_STATES
            entry['tabular'] += row['status'] == 'tabular'
        groups = [{'value': name} | folders[name] for name in sorted(folders)]
        kinds = {}
        for row in rows:
            kinds[row['kind'] or ''] = kinds.get(row['kind'] or '', 0) + 1
        return _result(db, index, 'sources', scope, key=None, groups=groups, total=len(groups),
                       kinds=dict(sorted(kinds.items(), key=lambda item: (-item[1], item[0]))))
    wanted = key.strip('/')
    found = [r for r in rows if _folder_of(r['path'], scope['folder']) == wanted or r['path'] == wanted]
    page = [{'path': r['path'], 'ref': reference(db, r['id'], 'd'), 'status': r['status'], 'words': r['words']}
            for r in found[offset:offset + limit]]
    cursor = offset + len(page)
    return _result(db, index, 'sources', scope, key=wanted, rows=page, total=len(found),
                   continua_offset=cursor if cursor < len(found) else None)


def inventory(index, facet=None, key=None, value=None, scope='root', limit=100, offset=0, *,
              orphans=False, broken=False, to=None, source=None, metadata=False, every=False, by=None, timeline=False,
              role=None, full=False, guide=True):
    """One facet of the collection, complete: groups with counts, or the rows behind one count."""
    from . import guides
    if facet is None:
        raise AtlasError('Name a facet: ' + ', '.join(sorted(set(FACETS))) + ', or a reading lens.')
    name = facet.casefold()
    if key is not None and value is None and '=' in key:
        key, value = (part.strip() for part in key.split('=', 1))
    with connect(index) as db:
        _census(db)
        if name not in FACETS:
            if role is not None and role.exposure.get('readings', False) is False:
                raise AtlasError('Not found: ' + facet)
            from . import readings
            if readings.has_lens(db, facet):
                scope_info = scope_of(db, scope, role=role)
                data = readings.inventory(index, facet, key, value, scope, limit, offset, by=by, timeline=timeline, every=every, role=role)
                data['guidance'] = guides.chain(index, [scope_info['path']], role=role) if guide else None
                return data
            raise AtlasError(f'Unknown facet or lens: {facet}. Facets: fields, links, dates, names, relations, sources'
                             + ('' if (role is not None and role.exposure.get('readings', False) is False) else readings.lens_hint(db)) + '.')
        scope = scope_of(db, scope, role=role)
        scope['compact_coverage'] = not full
        scope['concise_statement'] = not full
        kind = FACETS[name]
        canonical = next(k for k, v in FACETS.items() if v == kind)
        if kind == 'field':
            data = _fields(db, index, scope, key, value, limit, offset)
        elif kind == 'link':
            data = _links(db, index, scope, limit, offset, orphans, broken, to, source, role=role)
        elif kind == 'date':
            data = _dates(db, index, scope, key, limit, offset, metadata)
        elif kind == 'name':
            data = _names(db, index, scope, key, limit, offset, every)
        elif kind == 'cue':
            data = _relations(db, index, scope, key, limit, offset)
        else:
            data = _sources(db, index, scope, key, limit, offset)
        data['facet'] = canonical
        data['guidance'] = guides.chain(index, [scope['path']], role=role) if guide else None
        return data


def _headings(db, sid, limit=8):
    return [r[0] for r in db.execute("SELECT title FROM nodes WHERE sid=? AND kind='heading' AND level<=3 ORDER BY start LIMIT ?",
                                     (sid, limit))]


def census_summary(db, index, scope):
    """Only indexed census aggregates. Coverage, tables and human observations stay live."""
    scope = scope | {'aggregates_only': True}
    where, params = _rows_where(scope)
    keys = [dict(r) for r in db.execute(
        'SELECT c.key key,count(DISTINCT c.sid) documents,count(DISTINCT c.value) distinct_values '
        f"FROM census c JOIN sources s ON s.id=c.sid WHERE c.facet='field' AND {where} GROUP BY c.key "
        'ORDER BY documents DESC,c.key LIMIT 24', params)]
    fields = []
    for item in keys[:12]:
        fields += [{'key': item['key'], 'value': r['value'], 'documents': r['documents']} for r in db.execute(
            'SELECT c.value value,count(DISTINCT c.sid) documents FROM census c JOIN sources s ON s.id=c.sid '
            f"WHERE c.facet='field' AND {where} AND c.key=? GROUP BY c.value ORDER BY documents DESC,c.value LIMIT 8",
            [*params, item['key']])]
    links = _links(db, index, scope, 8, 0, False, False, None, None)
    orphans = _links(db, index, scope, 1, 0, True, False, None, None)['total']
    years = lambda metadata: _dates(db, index, scope, None, 100, 0, metadata)['groups']
    relations = {r['value']: r['rows'] for r in _relations(db, index, scope, None, 100, 0)['groups']}
    return {'field_keys': keys, 'fields': fields,
            'links': links['totals'] | {'orphans': orphans, 'most_cited': links['groups']},
            'time': {'document_dates': _document_dates(db, scope), 'years': years(False), 'metadata_years': years(True)},
            'names': _name_groups(db, scope, 24), 'relations': relations}


def summary(index, scope='root', budget=6000, as_json=False, role=None, *, full=False, guide=True):
    """The map of content: what the collection holds, what it states about itself, what was not read."""
    from . import guides
    if not 1200 <= budget <= 200000:
        raise AtlasError('overview: --max-chars 1200–200000.')
    with connect(index) as db:
        db.execute('BEGIN')
        _census(db)
        scope = scope_of(db, scope, role=role)
        scope['compact_coverage'] = not full
        done = completeness(db, index, scope)
        stored = None
        if role is None and scope['where'] == '1' and meta(db, 'root_summary_edition') == done['edition']:
            stored = meta(db, 'root_census_summary_v1')
        facets = json.loads(stored) if stored is not None else census_summary(db, index, scope)
        sources = db.execute(f"SELECT s.id,s.path,s.status,s.words,s.kind FROM sources s WHERE {scope['where']} ORDER BY s.path",
                             scope['params']).fetchall()
        dates = {r['sid']: r['value'] for r in db.execute(
            f"SELECT c.sid,c.value FROM census c JOIN sources s ON s.id=c.sid WHERE c.facet='docdate' AND {scope['where']}",
            scope['params'])}
        folders, kinds = {}, {}
        for row in sources:
            kinds[row['kind'] or ''] = kinds.get(row['kind'] or '', 0) + 1
            entry = folders.setdefault(_folder_of(row['path'], scope['folder']),
                                       {'sources': 0, 'words': 0, 'documents': [], 'omitted': 0})
            entry['sources'] += 1
            entry['words'] += row['words'] or 0
            if len(entry['documents']) < (60 if full else 6):
                entry['documents'].append({'path': row['path'], 'words': row['words'] or 0, 'status': row['status'],
                                           'date': dates.get(row['id']), 'headings': _headings(db, row['id'])})
            else:
                entry['omitted'] += 1
        from . import memory, readings
        notes_counts = {}
        if memory.exists(db):
            for nr in memory.notes(index, role=role):
                notes_counts[nr['status']] = notes_counts.get(nr['status'], 0) + 1
        tab_prefix = scope['label'] if scope['where'].startswith('(s.id=?)') or scope['where'] == 's.id=?' else scope['folder']
        tab_summary, table_count = tables.overview_page(
            index,
            scope_prefix='' if scope['label'] == 'whole collection' else tab_prefix.split(' · ')[0],
            allowed_paths=role, limit=None if full else 4,
        )
        twins = json.loads(meta(db, 'twins', '[]'))
        if role is not None:
            twins = [t for t in twins if role.allows_path(t['pdf']) and role.allows_path(t['text'])]
        readings_ov = (
            {'lenses': [], 'insights': []}
            if (role is not None and role.exposure.get('readings', False) is False)
            else readings.overview(db, index, scope, role=role)
        )
        guidance = guides.chain(index, [scope['path']], role=role) if guide else None
        data = facets | {'scope': scope['label'],
                'collection': {'sources': len(sources), 'read': done['read'], 'passages': done['passages'],
                               'words': sum(r['words'] or 0 for r in sources), 'built': done['built'],
                               'kinds': dict(sorted(kinds.items(), key=lambda item: (-item[1], item[0])))},
                'completeness': done,
                'guidance': guidance,
                'tables': tab_summary, 'table_count': table_count,
                'cross_format_twins': twins if full else twins[:6], 'twin_count': len(twins),
                'folders': [{'folder': name} | folders[name] for name in sorted(folders)],
                'notes': notes_counts,
                'readings': readings_ov}
    return data if as_json else render_summary(data, budget)


def _fit(lines, room):
    """As many whole lines as fit; the number of lines left out."""
    kept, used = [], 0
    for line in lines:
        if used + len(line) + 1 > room:
            break
        kept.append(line)
        used += len(line) + 1
    return kept, len(lines) - len(kept)


def render_summary(data, budget):
    c, done = data['collection'], data['completeness']
    head = [f"# Overview: {data['scope']}",
            f"{c['sources']} sources, {c['words']} words, {c['passages']} passages; "
            + ', '.join(f'{n} {kind or "no extension"}' for kind, n in list(c['kinds'].items())[:6]) + '.',
            clean(done['statement'], max(200, budget // 3)), '']
    tail = ['', 'A question about one text: consult "words". A question about the whole: overview FACET '
            '(fields, links, dates, names, relations, sources) or a reading lens.']
    sections = []
    if data['readings']['lenses']:
        from . import readings
        sections.append(readings.render_overview(data['readings']))
    if data.get('tables'):
        tblock = ['## Tables — structured datasets in tables.sqlite']
        for t in data['tables'][:16]:
            pk = ', '.join(t['primary_key_cols']) or 'none'
            sheet = f' (sheet: {t["sheet"]})' if t['sheet'] else ''
            line = f"{t['name']}{sheet}: {t['row_count']} rows, {t['col_count']} cols, keys=[{pk}] ({t['source_path']})"
            tblock.append(clean(line, 155))
            if t['top_groups']:
                g = t['top_groups'][0]
                top_s = ', '.join(f"{clean(str(v), 25)} ({n})" for v, n in g['top'][:4])
                tblock.append(f"  {g['column']} ({g['distinct']} values): {top_s}")
            if t['numeric_ranges']:
                nr = t['numeric_ranges'][0]
                tblock.append(f"  {nr['column']}: {nr['min']}..{nr['max']}" + (f" (avg {nr['avg']:.2f})" if nr['avg'] is not None else ''))
            if t['candidate_joins']:
                tblock.append('  candidate joins: ' + '; '.join(t['candidate_joins'][:4]))
        tblock.append('→ table list | table schema NAME | table query NAME "TERMS" | table count NAME')
        sections.append(tblock)
    if data.get('cross_format_twins'):
        twblock = ['## Cross-format twins detected (same stem + verified word overlap)']
        for tw in data['cross_format_twins'][:10]:
            state = 'skipped (prefer_text_twins)' if tw['skipped'] else 'both indexed'
            twblock.append(f"- {tw['pdf']} ↔ {tw['text']} ({state})")
        shown = min(10, len(data['cross_format_twins']))
        if data.get('twin_count', shown) > shown:
            twblock.append(f"{data['twin_count'] - shown} more pair(s): overview --full --json.")
        sections.append(twblock)
    contents = ['## Contents — headings the documents state themselves']
    for folder in data['folders']:
        contents.append(f"{folder['folder'] or '(top level)'}/ — {folder['sources']} documents, {folder['words']} words")
        base = folder['folder']
        for doc in folder['documents'][:12]:
            name = doc['path'][len(base) + 1:] if base and doc['path'].startswith(base + '/') else doc['path']
            flag = ('' if doc['status'] in ('ok', 'vuoto')
                    else ' [TABULAR]' if doc['status'] == 'tabular'
                    else ' [SKIPPED TWIN]' if doc['status'] == 'skipped_twin'
                    else ' [NOT READ]')
            when = f" ({doc['date']})" if doc['date'] else ''
            contents.append('  ' + clean(f"{name}{when}{flag}: " + ' · '.join(doc['headings']), 148) if doc['headings']
                            else f'  {name}{when}{flag}')
        left = folder['sources'] - min(12, len(folder['documents']))
        if left > 0:
            contents.append(f'  … {left} more: overview sources "{base}"')
    sections.append(contents)
    if data['field_keys']:
        block = ['## Stated metadata — front matter fields, exact']
        for item in data['field_keys'][:12]:
            values = [f for f in data['fields'] if f['key'] == item['key']]
            if item['distinct_values'] <= 8:
                shown = ' · '.join(f"{clean(v['value'], 40) or '(empty)'} {v['documents']}" for v in values)
            else:
                shown = (f"{item['distinct_values']} distinct values; most frequent: "
                         + ' · '.join(f"{clean(v['value'], 30)} {v['documents']}" for v in values[:3]))
            block.append(f"{item['key']} ({item['documents']} documents): {shown}")
        block.append(f"→ overview fields {data['field_keys'][0]['key']}   (every value, and the documents without it)")
        sections.append(block)
    links = data['links']
    if links['links']:
        block = ['## Links the documents state',
                 f"{links['links']} links: {links['resolved']} to documents of the collection, {links['missing']} to nothing, "
                 f"{links['ambiguous']} ambiguous, {links['external']} external. {links['orphans']} documents nobody links to."]
        if links['most_cited']:
            block.append('Most cited: ' + ' · '.join(f"{g['value']} ({g['documents']})" for g in links['most_cited'][:6]))
        block.append('→ overview links --orphans | --broken | --to PATH')
        sections.append(block)
    time = data['time']
    if time['years'] or time['document_dates']['documents']:
        block = ['## Time']
        dd = time['document_dates']
        if dd['documents']:
            block.append(f"Dated documents: {dd['documents']}, from {dd['first']} to {dd['last']}.")
        if time['years']:
            block.append('Years written in the text (documents): ' + ' · '.join(f"{g['value']} ({g['documents']})" for g in time['years'][-14:]))
        block.append('→ overview dates YEAR')
        sections.append(block)
    if data['names']:
        sections.append(['## Names — capitalised terms written inside sentences; candidates, not verified (documents)',
                         ' · '.join(f"{n['value']} {n['documents']}" for n in data['names']),
                         '→ overview names NAME   (where it is written, first and last dated document)'])
    if data['relations']:
        sections.append(['## Relation cues — pattern matches, to verify',
                         ' · '.join(f'{name} {count}' for name, count in data['relations'].items()),
                         '→ overview relations ' + next(iter(data['relations']))])
    from . import guides as guides_mod
    g_prefix = guides_mod.format_chain(data['guidance']) if data.get('guidance') else ''
    room = max(0, budget - len(g_prefix) - sum(len(line) + 1 for line in head + tail) - 2)
    body = []
    for section in sections:
        if room < 120:
            break
        # The table of contents can be long: it never takes more than half of what is left.
        kept, left = _fit(section, min(room, max(room // 2, 400)) if section is contents else room)
        if len(kept) < 2:
            continue
        if left:
            note = f'  … {left} more lines: raise --max-chars'
            if sum(len(line) + 1 for line in kept) + len(note) + 1 > room:
                kept = kept[:-1]
            kept.append(note)
        body += kept + ['']
        room -= sum(len(line) + 1 for line in kept) + 1
        if room < 120:
            break
    return (g_prefix + '\n'.join(head + body + tail))[:budget]


def render(data, budget=6000):
    """An inventory as text. The JSON form holds the same records."""
    from . import guides as guides_mod
    g_prefix = guides_mod.format_chain(data['guidance']) if data.get('guidance') else ''
    if 'lens' in data:
        from . import readings
        body_budget = max(400, budget - len(g_prefix)) if g_prefix else budget
        return g_prefix + readings.render_inventory(data, body_budget)
    title = data['facet'] + ''.join(f' {part}' for part in (data.get('key'), data.get('value')) if part)
    if data.get('view'):
        title += ' — ' + data['view']
    lines = [f"# Overview {title} · {data['scope']}", data['completeness']['statement'], data['method'], '']
    if 'totals' in data:
        t = data['totals']
        lines.append(f"{t['links']} links: {t['resolved']} resolved, {t['missing']} missing, {t['ambiguous']} ambiguous, {t['external']} external.")
    if 'document_dates' in data and data['document_dates']['documents']:
        dd = data['document_dates']
        lines.append(f"Dated documents: {dd['documents']}, from {dd['first']} to {dd['last']}.")
    for group in data.get('groups', []):
        if data['facet'] == 'names':
            span = f", {group['first']} → {group['last']}" if group.get('first') else ''
            lines.append(f"- {group['value']}: {group['documents']} documents, {group['passages']} passages, "
                         f"{group['occurrences']} occurrences{span}")
        elif data['facet'] == 'sources':
            lines.append(f"- {group['value'] or '(top level)'}/: {group['documents']} documents, {group['words']} words"
                         + (f", {group['not_extracted']} NOT READ" if group['not_extracted'] else ''))
        elif data['facet'] == 'relations':
            lines.append(f"- {group['value']}: {group['rows']} sentences in {group['documents']} documents")
        else:
            lines.append(f"- {clean(str(group['value']), 120) or '(empty)'}: {group['documents']}"
                         + (f" documents, {group['distinct_values']} distinct values" if 'distinct_values' in group else ''))
    if data.get('missing'):
        missing = data['missing']
        lines.append(f"Documents read that do not state `{data['key']}`: {missing['documents']}"
                     + (': ' + _some(missing['paths'], 12) if missing['paths'] else '') + '.')
    for row in data.get('rows', []):
        where = f"{row['path']}:{row['line']}" if row.get('line') else row['path']
        if 'text' not in row:
            lines.append(f"- {where} → {row['ref']}")
            continue
        extra = ''
        if 'resolved' in row:
            extra = ' → ' + (row['resolved'] or row['state'].upper())
        elif 'precision' in row:
            extra = f" = {row['value']}"
        check = '' if row['verified'] else '  [NOT VERIFIED AGAINST THE TEXT]'
        lines.append(f"- {where} → {row['ref']}{extra}: {clean(row['text'], 220)}{check}")
    if data.get('rows') is not None:
        lines.append(f"{len(data['rows'])} of {data['total']} rows shown; each is read back from the indexed text and compared with its hash.")
    if data.get('continua_offset') is not None:
        lines.append(f"INCOMPLETE LIST. Continue with --offset {data['continua_offset']}.")
    text = g_prefix + '\n'.join(lines)
    if len(text) > budget:
        text = text[:max(100, budget - 90)].rsplit('\n', 1)[0] + '\nOutput cut by --max-chars: raise it, lower --limit, or use --json.'
    return text + '\n'


def hints(index, query, scope='root', limit=6, role=None):
    """For a question about the whole collection: the counts a search cannot give.

    Returns None for an ordinary question. Matching is lexical: a word of the
    question equals a field name, a field value, a recorded name, a relation
    or a reading kind. The count is exact; whether it is the count that was
    meant is for the reader to judge.
    """
    strong, weak = bool(STRONG.search(query)), bool(WEAK.search(query))
    if not (strong or weak):
        return None
    terms = [t for t in query_words(query) if not t.startswith('atlasexact')]
    found = []
    try:
        with connect(index) as db:
            _census(db)
            scope = scope_of(db, scope, role=role)
            scope['compact_coverage'] = True
            where, params = _rows_where(scope)
            slots = ','.join('?' for _ in terms)
            used = set()
            if terms:
                for row in db.execute(
                        'SELECT c.key,c.value,count(DISTINCT c.sid) documents,count(*) rows FROM census c JOIN sources s ON s.id=c.sid '
                        f"WHERE c.facet='field' AND {where} AND lower(c.value) IN ({slots}) GROUP BY c.key,c.value "
                        'ORDER BY documents DESC LIMIT 12', [*params, *terms]):
                    used.add(row['key'])
                    found.append((3 if row['key'].casefold() in terms else 1,
                                  {'facet': 'fields', 'key': row['key'], 'value': row['value'], 'documents': row['documents'],
                                   'rows': row['rows'], 'label': f"{row['key']} = {row['value']}: {row['documents']} documents",
                                   'command': f"overview fields {row['key']}={row['value']}"}))
                for row in db.execute(
                        'SELECT c.key,count(DISTINCT c.sid) documents,count(DISTINCT c.value) distinct_values FROM census c '
                        f"JOIN sources s ON s.id=c.sid WHERE c.facet='field' AND {where} AND lower(c.key) IN ({slots}) "
                        'GROUP BY c.key', [*params, *terms]):
                    if row['key'] not in used:
                        found.append((2, {'facet': 'fields', 'key': row['key'], 'value': None, 'documents': row['documents'],
                                          'label': f"{row['key']}: stated by {row['documents']} documents, "
                                                   f"{row['distinct_values']} distinct values",
                                          'command': f"overview fields {row['key']}"}))
                written = [n['value'] for n in census.find_names(query)]
                for row in db.execute(
                        'SELECT c.value,count(DISTINCT c.sid) documents,count(*) passages FROM census c JOIN sources s ON s.id=c.sid '
                        f"WHERE c.facet='name' AND {where} AND (lower(c.value) IN ({slots}) OR c.value IN ({','.join('?' for _ in written) or 'NULL'})) "
                        'GROUP BY c.value HAVING sum(c.mid)>=1 ORDER BY documents DESC LIMIT 4', [*params, *terms, *written]):
                    found.append((2, {'facet': 'names', 'key': None, 'value': row['value'], 'documents': row['documents'],
                                      'rows': row['passages'],
                                      'label': f"{row['value']}: named in {row['documents']} documents ({row['passages']} passages)",
                                      'command': f"overview names \"{row['value']}\""}))
                for year in [t for t in terms if re.fullmatch(r'(?:19|20)\d{2}', t)]:
                    row = db.execute('SELECT count(DISTINCT c.sid) documents,count(*) rows FROM census c JOIN sources s ON s.id=c.sid '
                                     f"WHERE c.facet='date' AND c.via='' AND {where} AND (c.value=? OR c.value LIKE ?)",
                                     [*params, year, year + '-%']).fetchone()
                    if row['rows']:
                        found.append((2, {'facet': 'dates', 'key': year, 'value': None, 'documents': row['documents'],
                                          'rows': row['rows'], 'label': f"{year}: written in {row['documents']} documents ({row['rows']} times)",
                                          'command': f'overview dates {year}'}))
            relation = next((RELATIONS.get(t, t) for t in terms if RELATIONS.get(t, t) in
                             ('exception', 'precondition', 'condition', 'scope', 'supersedes')), None)
            if relation:
                row = db.execute('SELECT count(DISTINCT c.sid) documents,count(*) rows FROM census c JOIN sources s ON s.id=c.sid '
                                 f"WHERE c.facet='cue' AND c.key=? AND {where}", [relation, *params]).fetchone()
                found.append((2, {'facet': 'relations', 'key': relation, 'value': None, 'documents': row['documents'],
                                  'rows': row['rows'],
                                  'label': f"{relation} cues: {row['rows']} sentences in {row['documents']} documents (pattern matches)",
                                  'command': f'overview relations {relation}'}))
            if any(re.match(r'(?:orphan|orfan|backlink|link|collegament|broken|rott)', t) for t in terms):
                totals = _links(db, index, scope, 1, 0, False, False, None, None, role=role)['totals']
                orphans = _links(db, index, scope, 1, 0, True, False, None, None, role=role)['total']
                found.append((2, {'facet': 'links', 'key': None, 'value': None, 'documents': orphans, 'rows': totals['links'],
                                  'label': f"links: {totals['links']} stated, {totals['missing']} to nothing; "
                                           f"{orphans} documents nobody links to",
                                  'command': 'overview links --orphans'}))
            if role is None or role.exposure.get('readings', False) is not False:
                from . import readings
                found += readings.hints(db, index, scope, terms, role=role)
            if not found and not strong:
                return None
            done = completeness(db, index, scope)
    except (AtlasError, sqlite3.Error):
        return None
    found.sort(key=lambda item: -item[0])
    chosen = [item for _, item in found[:limit]]
    for item in chosen:
        if ' ' in str(item.get('value') or '') and item['facet'] == 'fields':
            item['command'] = f"overview fields \"{item['key']}={item['value']}\""
    return {'hints': chosen, 'completeness': done,
            'note': 'A search returns passages that contain the words: examples, never a total. '
                    + ('These counts cover the whole scope and list their rows.' if chosen else
                       'Nothing stated in the documents matches these words: run `overview` to see what can be counted, '
                       'or read the collection through a lens (`study`) to record what is not written literally.')}


def format_hints(data):
    if not data:
        return ''
    lines = ['[VIEW FROM ABOVE — this question is about the whole collection, not one passage. ' + data['note'] + ']',
             data['completeness']['statement']]
    lines += [f"- {item['label']}  →  {item['command']}" for item in data['hints']]
    lines.append('Whole map: overview')
    return '\n'.join(lines) + '\n\n'
