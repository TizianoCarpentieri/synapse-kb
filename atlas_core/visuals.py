"""Offline governance, graph-theory analytics, topology and evidence snapshots; zero remote resources."""
from __future__ import annotations

from collections import defaultdict, deque
from datetime import datetime, timezone
import hashlib
from importlib.resources import files
from itertools import count
import json
import os
from pathlib import Path, PurePosixPath
import re

from .common import ACCOUNTED_STATES, AtlasError, clean, safe_child
from .index import connect, meta, reference
from .memory import eligible, exists
from .view import check_source


def _top_folder(path: str) -> str:
    parts = PurePosixPath(path).parts
    return parts[0] if len(parts) > 1 else 'Root'


def _safe_json_loads(raw, default):
    if not raw:
        return default
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return default


def _compute_graph_analytics(all_nodes: dict[str, dict], macro_edges: list[dict], total_passage_edges: int):
    """Deterministic pure-Python graph analytics (PageRank authority, components, hubs, bridges, hotspots)."""
    node_ids = sorted(all_nodes)
    in_deg = defaultdict(int)
    out_deg = defaultdict(int)
    in_weight = defaultdict(int)
    out_weight = defaultdict(int)
    cross_doc_deg = defaultdict(int)
    exception_deg = defaultdict(int)
    neighbor_docs = defaultdict(set)
    out_adj = defaultdict(list)
    undir = defaultdict(set)
    by_kind = defaultdict(int)
    by_origin = defaultdict(int)
    cross_doc_edges = 0

    for e in macro_edges:
        s, t = e['source'], e['target']
        if s not in all_nodes or t not in all_nodes or s == t:
            continue
        w = max(1, int(e.get('count') or 1))
        kind = e.get('kind') or 'unknown'
        origin = e.get('origin') or 'heuristic'
        by_kind[kind] += 1
        by_origin[origin] += 1
        out_deg[s] += 1
        in_deg[t] += 1
        out_weight[s] += w
        in_weight[t] += w
        out_adj[s].append((t, w))
        undir[s].add(t)
        undir[t].add(s)
        sp, tp = all_nodes[s]['path'], all_nodes[t]['path']
        if sp != tp:
            cross_doc_edges += 1
            cross_doc_deg[s] += 1
            cross_doc_deg[t] += 1
            neighbor_docs[s].add(tp)
            neighbor_docs[t].add(sp)
        if kind in ('eccezione_deroga', 'prerequisito_vincolo'):
            exception_deg[s] += 1
            exception_deg[t] += 1

    linked_ids = sorted(nid for nid in node_ids if in_deg[nid] > 0 or out_deg[nid] > 0)
    isolated_count = len(node_ids) - len(linked_ids)

    # Weakly connected components (deterministic BFS)
    comp_of = {}
    visited = set()
    raw_comps = []
    for nid in linked_ids:
        if nid in visited:
            continue
        q = deque([nid])
        members = []
        visited.add(nid)
        while q:
            cur = q.popleft()
            members.append(cur)
            for nb in sorted(undir[cur]):
                if nb not in visited:
                    visited.add(nb)
                    q.append(nb)
        raw_comps.append(members)

    # Deterministic PageRank authority over linked nodes (18 iterations, d=0.85)
    pr = {}
    if linked_ids:
        n_l = len(linked_ids)
        scores = {nid: 1.0 / n_l for nid in linked_ids}
        damping = 0.85
        for _ in range(18):
            dangling = sum(scores[nid] for nid in linked_ids if not out_adj[nid])
            base = (1.0 - damping) / n_l + damping * dangling / n_l
            nxt = {nid: base for nid in linked_ids}
            for nid in linked_ids:
                edges_out = out_adj[nid]
                if not edges_out:
                    continue
                tot_w = sum(w for _, w in edges_out)
                share = damping * scores[nid] / tot_w
                for tgt, w in edges_out:
                    nxt[tgt] += share * w
            scores = nxt
        max_pr = max(scores.values()) or 1.0
        pr = {nid: round((val / max_pr) * 100.0, 1) for nid, val in scores.items()}

    # Assign component IDs sorted by size desc
    comp_edge_counts = defaultdict(int)
    temp_comp = {}
    for idx, members in enumerate(raw_comps):
        for m in members:
            temp_comp[m] = idx
    comp_kinds = defaultdict(lambda: defaultdict(int))
    for e in macro_edges:
        s, t = e['source'], e['target']
        if s in temp_comp and t in temp_comp and temp_comp[s] == temp_comp[t]:
            cid = temp_comp[s]
            comp_edge_counts[cid] += 1
            comp_kinds[cid][e.get('kind') or 'unknown'] += 1

    ordered_comps = sorted(
        enumerate(raw_comps),
        key=lambda item: (-len(item[1]), -comp_edge_counts[item[0]], min(item[1])),
    )
    components = []
    for rank, (old_idx, members) in enumerate(ordered_comps, 1):
        cid = f'C{rank}'
        for m in members:
            comp_of[m] = cid
        docs = sorted({all_nodes[m]['path'] for m in members if all_nodes[m].get('type') != 'note'})
        anchor = max(members, key=lambda m: (in_deg[m] + out_deg[m], pr.get(m, 0.0), m))
        top_kind = max(comp_kinds[old_idx].items(), key=lambda kv: (kv[1], kv[0]))[0] if comp_kinds[old_idx] else ''
        if rank <= 20:
            components.append({
                'id': cid,
                'size': len(members),
                'edges': comp_edge_counts[old_idx],
                'docs': docs[:12],
                'doc_count': len(docs),
                'top_kind': top_kind,
                'anchor_id': anchor,
                'anchor_label': all_nodes[anchor]['label'],
                'anchor_path': all_nodes[anchor]['path'],
            })

    def node_metrics(nid: str) -> dict:
        n = all_nodes[nid]
        return {
            'id': nid,
            'label': n['label'],
            'path': n['path'],
            'folder': n['folder'],
            'line': n.get('line', 1),
            'type': n.get('type', 'section'),
            'in_deg': in_deg[nid],
            'out_deg': out_deg[nid],
            'degree': in_deg[nid] + out_deg[nid],
            'in_weight': in_weight[nid],
            'out_weight': out_weight[nid],
            'cross_doc_deg': cross_doc_deg[nid],
            'distinct_neighbor_docs': len(neighbor_docs[nid]),
            'exception_deg': exception_deg[nid],
            'centrality': pr.get(nid, 0.0),
            'component_id': comp_of.get(nid, ''),
            'command': n['command'],
        }

    ranked_hubs = sorted(
        linked_ids,
        key=lambda nid: (-in_deg[nid] - out_deg[nid], -pr.get(nid, 0.0), -exception_deg[nid], nid),
    )
    top_hubs = [node_metrics(nid) for nid in ranked_hubs[:30]]

    ranked_exceptions = sorted(
        (nid for nid in linked_ids if exception_deg[nid] > 0),
        key=lambda nid: (-exception_deg[nid], -in_deg[nid] - out_deg[nid], nid),
    )
    exception_hotspots = [node_metrics(nid) for nid in ranked_exceptions[:20]]

    ranked_bridges = sorted(
        (nid for nid in linked_ids if len(neighbor_docs[nid]) >= 1),
        key=lambda nid: (-len(neighbor_docs[nid]), -cross_doc_deg[nid], -pr.get(nid, 0.0), nid),
    )
    bridges = [node_metrics(nid) for nid in ranked_bridges[:20]]

    # Per-document graph risk profile
    doc_prof = {}
    for nid, n in all_nodes.items():
        if n.get('type') == 'note':
            continue
        p = n['path']
        d = doc_prof.setdefault(p, {
            'path': p, 'folder': n['folder'], 'sections': 0, 'linked_sections': 0,
            'isolated_sections': 0, 'in_edges': 0, 'out_edges': 0, 'exceptions': 0, 'prerequisites': 0,
        })
        d['sections'] += 1
        if in_deg[nid] > 0 or out_deg[nid] > 0:
            d['linked_sections'] += 1
        else:
            d['isolated_sections'] += 1
    for e in macro_edges:
        s, t = e['source'], e['target']
        if s not in all_nodes or t not in all_nodes or s == t:
            continue
        sp, tp = all_nodes[s]['path'], all_nodes[t]['path']
        if sp in doc_prof:
            doc_prof[sp]['out_edges'] += 1
            if e['kind'] == 'eccezione_deroga':
                doc_prof[sp]['exceptions'] += 1
            elif e['kind'] == 'prerequisito_vincolo':
                doc_prof[sp]['prerequisites'] += 1
        if tp in doc_prof:
            doc_prof[tp]['in_edges'] += 1

    # Compact full section graph for fast 1-hop / 2-hop Ego-Graph exploration in the browser
    # Keep top 800 linked nodes (plus up to 50 unlinked if very small corpus) and up to 1400 edges between them.
    selected_ids = list(ranked_hubs[:800])
    if len(selected_ids) < 60:
        selected_set = set(selected_ids)
        selected_ids += [nid for nid in node_ids if nid not in selected_set][:60 - len(selected_ids)]
    selected_set = set(selected_ids)
    sg_nodes = [node_metrics(nid) for nid in selected_ids]
    sg_edges_raw = [
        e for e in macro_edges
        if e['source'] in selected_set and e['target'] in selected_set and e['source'] != e['target']
    ]
    sg_edges_raw.sort(
        key=lambda e: (
            0 if e.get('origin') == 'explicit' else 1 if e.get('origin') in ('stated', 'reference') else 2,
            0 if e.get('kind') in ('eccezione_deroga', 'prerequisito_vincolo') else 1,
            -int(e.get('count') or 1),
            -float(e.get('score') or 0),
        )
    )
    sg_edges = [
        {
            's': e['source'],
            't': e['target'],
            'kind': e['kind'],
            'origin': e['origin'],
            'count': int(e.get('count') or 1),
            'score': e.get('score', 0),
            'anchor': e.get('anchor', ''),
            'cue': clean(e.get('cue', ''), 200),
            'src_ref': e.get('src_ref', ''),
            'dst_ref': e.get('dst_ref', ''),
        }
        for e in sg_edges_raw[:1400]
    ]

    total_macro_edges = sum(by_kind.values())
    analytics = {
        'summary': {
            'nodes': len(node_ids),
            'linked_nodes': len(linked_ids),
            'isolated_nodes': isolated_count,
            'edges': total_macro_edges,
            'passage_edges': total_passage_edges,
            'connected_components': len(ordered_comps),
            'largest_component_size': len(ordered_comps[0][1]) if ordered_comps else 0,
            'cross_doc_edges': cross_doc_edges,
            'cross_doc_ratio': round(cross_doc_edges / total_macro_edges, 3) if total_macro_edges else 0.0,
            'exceptions_count': by_kind.get('eccezione_deroga', 0),
            'prerequisites_count': by_kind.get('prerequisito_vincolo', 0),
            'by_kind': dict(sorted(by_kind.items(), key=lambda kv: (-kv[1], kv[0]))),
            'by_origin': dict(sorted(by_origin.items(), key=lambda kv: (-kv[1], kv[0]))),
        },
        'top_hubs': top_hubs,
        'exception_hotspots': exception_hotspots,
        'bridges': bridges,
        'components': components,
        'doc_profiles': sorted(doc_prof.values(), key=lambda d: (-(d['exceptions'] + d['prerequisites']), -(d['in_edges'] + d['out_edges']), d['path'])),
    }
    section_graph = {
        'nodes': sg_nodes,
        'edges': sg_edges,
        'truncated_nodes': max(0, len(linked_ids) - len(selected_set)),
        'truncated_edges': max(0, len(sg_edges_raw) - len(sg_edges)),
    }
    return analytics, section_graph


def export_graph(index: Path, role=None, output_dir: Path | None = None):
    """Build offline graph.json, interactive CTO governance & graph-theory console graph.html and Obsidian vault.

    When `role` is provided, every hidden source, table, join, dependency edge, note, guide,
    hygiene notice and other role definition is physically excluded from the exported bundle.
    """
    from . import guides, roles as roles_mod, tables as tables_mod

    index = Path(index)
    with connect(index) as db:
        if not exists(db) or meta(db, 'graph_edition') != meta(db, 'edition'):
            raise AtlasError('Graph missing or stale. Run update or graph --rebuild.')
        all_sources = [dict(s) for s in db.execute('SELECT * FROM sources ORDER BY path')]
        if role is not None:
            sources = {s['id']: s for s in all_sources if role.allows_path(s['path'])}
        else:
            sources = {s['id']: s for s in all_sources}
        for sid, source in sources.items():
            if source['status'] in ('ok', 'vuoto'):
                check_source(db, index, sid, verify=True)

        passages, sections = {}, {}
        passage_count_by_sid = defaultdict(int)
        section_set_by_sid = defaultdict(set)
        for row in db.execute('SELECT * FROM nodes WHERE kind="passage" ORDER BY id'):
            if row['sid'] not in sources:
                continue
            src = sources[row['sid']]
            crumbs = _safe_json_loads(row['crumbs'], [])
            section_key = src['path'] + '::' + (crumbs[0] if crumbs else Path(src['path']).stem)
            section_id = 'section-' + hashlib.sha256(section_key.encode()).hexdigest()[:16]
            folder = _top_folder(src['path'])
            ref = reference(db, row['id'])
            item = dict(
                id=ref, label=' > '.join(crumbs) or row['label'],
                path=src['path'], line=row['line'], folder=folder, section=section_id,
                command='python atlas.py read ' + ref + ' --vicini 1',
            )
            passages[row['id']] = item
            passage_count_by_sid[row['sid']] += 1
            section_set_by_sid[row['sid']].add(section_id)
            sections.setdefault(section_id, dict(item, id=section_id, label=crumbs[0] if crumbs else src['path'], type='section'))

        rows = [dict(r) for r in db.execute(
            'SELECT src,dst,kind,anchor,cue,score,origin,relation,NULL note_id FROM dependencies '
            'UNION ALL '
            'SELECT src,dst,kind,anchor,cue,score,"explicit" origin,"" relation,note_id FROM manual_edges '
            'ORDER BY score DESC,src,dst'
        )]
        active_notes = {}
        for r in db.execute('SELECT * FROM shared_notes ORDER BY id'):
            rd = dict(r)
            if not eligible(rd):
                continue
            if role is not None and not role.allows_note(rd):
                continue
            active_notes[rd['id']] = rd
        rows = [r for r in rows if not r['note_id'] or r['note_id'] in active_notes]
        links = [dict(r) for r in db.execute('SELECT * FROM note_links ORDER BY note_id,node_id')
                 if r['note_id'] in active_notes and r['node_id'] in passages]

        edition = meta(db, 'edition')
        raw_twins = _safe_json_loads(meta(db, 'twins'), [])
        raw_notices_map = _safe_json_loads(meta(db, 'candidate_notices'), {})
        source_refs = {sid: reference(db, sid, 'd') for sid in sources}

        by_sha = defaultdict(list)
        for s in sources.values():
            if s.get('sha'):
                by_sha[s['sha']].append(s['path'])
        duplicates = [{'sha256': sha[:16], 'paths': sorted(paths)} for sha, paths in sorted(by_sha.items()) if len(paths) > 1]

    visible_paths = {s['path'] for s in sources.values()}
    twins = [
        {
            'text_path': t.get('text') or t.get('text_path', ''),
            'binary_path': t.get('pdf') or t.get('binary_path', ''),
            'action': t.get('status') or t.get('action') or ('skipped_twin' if t.get('skipped') else 'detected'),
            'overlap': t.get('overlap'),
        }
        for t in raw_twins
        if (t.get('text') or t.get('text_path')) in visible_paths and (t.get('pdf') or t.get('binary_path')) in visible_paths
    ]
    candidate_notices = []
    if isinstance(raw_notices_map, dict):
        for npath, nlist in sorted(raw_notices_map.items()):
            if npath in visible_paths:
                for n in (nlist or ()):
                    candidate_notices.append({
                        'path': npath,
                        'position': n.get('position', 'notice'),
                        'excerpt': n.get('excerpt') or n.get('text', ''),
                    })
    elif isinstance(raw_notices_map, list):
        for n in raw_notices_map:
            if n.get('path') in visible_paths:
                candidate_notices.append(n)

    # Tabular catalog (role-filtered when role is active).
    tlist = tables_mod.list_tables(index, allowed_paths=role)
    table_items = []
    table_by_source = {}
    total_table_rows = 0
    for t in tlist['tables']:
        schema = tables_mod.table_schema(index, t['name'], allowed_paths=role)
        total_table_rows += t['row_count']
        table_by_source[t['source_path']] = t
        table_items.append({
            'name': t['name'],
            'source_path': t['source_path'],
            'folder': _top_folder(t['source_path']),
            'rows': t['row_count'],
            'cols': t['col_count'],
            'keys': t['primary_key_cols'],
            'fts': t['has_fts'],
            'sha256': (schema.get('source_sha') or '')[:16],
            'columns': [
                {
                    'name': c['col_name'],
                    'type': c['type'],
                    'distinct': c['distinct_count'],
                    'distinct_exact': c.get('distinct_exact', True),
                    'nulls': c['null_count'],
                    'non_numeric_rows': c.get('non_numeric_rows', 0),
                    'min_val': c.get('min'),
                    'max_val': c.get('max'),
                    'avg_val': round(c['avg'], 4) if c.get('avg') is not None else None,
                    'top_values': (c.get('top_values') or [])[:8],
                    'fts_weight': 4.0 if c.get('in_fts') else 0.0,
                }
                for c in schema.get('columns', [])
            ],
            'commands': {
                'schema': f'python atlas.py table schema {t["name"]}',
                'query': f'python atlas.py table query {t["name"]} "TERM" --limit 20',
                'count': f'python atlas.py table count {t["name"]}',
            },
        })
    table_joins = [
        {
            'left_table': j['left_table'], 'left_col': j['left_col'],
            'right_table': j['right_table'], 'right_col': j['right_col'],
            'cardinality': j['cardinality'], 'overlap': j['overlap_ratio'],
            'origin': j['origin'],
        }
        for j in tlist['joins']
    ]

    # Build passage/section edges and aggregate document-to-document topology.
    edges = []
    macro = {}
    doc_edge_agg = {}
    out_by_path = defaultdict(int)
    inc_by_path = defaultdict(int)
    for row in rows:
        src, dst = passages.get(row['src']), passages.get(row['dst'])
        if not src or not dst:
            continue
        edge = dict(
            source=src['id'], target=dst['id'], kind=row['kind'], cue=row['cue'],
            anchor=row['anchor'], score=row['score'], origin=row['origin'],
            relation=row['relation'], count=1,
        )
        edges.append(edge)
        if src['section'] != dst['section']:
            key = (src['section'], dst['section'], row['kind'])
            if key not in macro:
                macro[key] = dict(edge, source=src['section'], target=dst['section'],
                                  src_ref=src['id'], dst_ref=dst['id'])
            else:
                macro[key]['count'] += 1
        if src['path'] != dst['path']:
            out_by_path[src['path']] += 1
            inc_by_path[dst['path']] += 1
            dkey = (src['path'], dst['path'], row['kind'])
            if dkey not in doc_edge_agg:
                doc_edge_agg[dkey] = {
                    'src_path': src['path'], 'dst_path': dst['path'],
                    'src_folder': src['folder'], 'dst_folder': dst['folder'],
                    'kind': row['kind'], 'origin': row['origin'],
                    'count': 1, 'top_score': row['score'],
                    'sample_anchor': row['anchor'], 'sample_cue': clean(row['cue'], 220),
                    'sample_src_ref': src['id'], 'sample_dst_ref': dst['id'],
                }
            else:
                entry = doc_edge_agg[dkey]
                entry['count'] += 1
                if row['score'] > entry['top_score']:
                    entry['top_score'] = row['score']
                    entry['sample_anchor'] = row['anchor']
                    entry['sample_cue'] = clean(row['cue'], 220)
                    entry['sample_src_ref'] = src['id']
                    entry['sample_dst_ref'] = dst['id']
                if row['origin'] == 'explicit':
                    entry['origin'] = 'explicit'
                elif row['origin'] in ('stated', 'reference') and entry['origin'] == 'heuristic':
                    entry['origin'] = row['origin']

    doc_links = sorted(
        doc_edge_agg.values(),
        key=lambda e: (0 if e['origin'] == 'explicit' else 1 if e['origin'] in ('stated', 'reference') else 2, -e['count'], -e['top_score']),
    )[:400]

    note_nodes = {}
    note_paths = defaultdict(set)
    for row in links:
        src = passages.get(row['node_id'])
        if not src:
            continue
        note = active_notes[row['note_id']]
        note_paths[note['id']].add(src['path'])
        edge = dict(
            source=src['id'], target='note-' + str(note['id']), kind='appunto_condiviso',
            cue=clean(note['body'], 220), anchor=row['anchor'], score=row['score'],
            origin=note['status'] + ' / ' + row['kind'], count=1,
            src_ref=src['id'], dst_ref='note-' + str(note['id']),
        )
        edges.insert(0, edge)
        key = (src['section'], edge['target'], edge['kind'])
        macro.setdefault(key, dict(edge, source=src['section']))

    note_summaries = []
    for note in active_notes.values():
        nid = 'note-' + str(note['id'])
        note_nodes[nid] = dict(
            id=nid, label=note['title'], path='appunti_condivisi.md', line=1,
            folder='Notes', type='note', command='python atlas.py notes ' + str(note['id']),
            status=note['status'], author=note['author'],
        )
        note_summaries.append({
            'id': note['id'], 'title': note['title'], 'kind': note.get('kind', 'appunto_condiviso'),
            'status': note['status'], 'author': note['author'],
            'body_preview': clean(note['body'], 220),
            'linked_paths': sorted(note_paths.get(note['id'], ())),
            'command': 'python atlas.py notes ' + str(note['id']),
        })

    # Real graph-theory metrics & navigable section graph
    all_macro_nodes = {**sections, **note_nodes}
    macro_edge_list = list(macro.values())
    graph_analytics, section_graph = _compute_graph_analytics(all_macro_nodes, macro_edge_list, len(edges))

    guides_list = guides.listing(index, role=role)
    guide_scopes = {g['scope'] for g in guides_list}

    gov_sources = []
    folder_agg = {}
    status_counts = defaultdict(int)
    total_words = 0
    for sid, s in sorted(sources.items(), key=lambda kv: kv[1]['path']):
        p = s['path']
        folder = _top_folder(p)
        status = s['status']
        status_counts[status] += 1
        words = int(s.get('words') or 0)
        total_words += words
        tinfo = table_by_source.get(p)
        warnings = _safe_json_loads(s.get('warnings'), [])
        cmd = (f'python atlas.py table schema {tinfo["name"]}' if tinfo
               else f'python atlas.py explore "{p}"')
        gov_sources.append({
            'id': sid,
            'ref': source_refs[sid],
            'path': p,
            'name': PurePosixPath(p).name,
            'ext': PurePosixPath(p).suffix.lower(),
            'folder': folder,
            'status': status,
            'accounted': status in ACCOUNTED_STATES,
            'words': words,
            'rows': tinfo['row_count'] if tinfo else None,
            'cols': tinfo['col_count'] if tinfo else None,
            'table_name': tinfo['name'] if tinfo else None,
            'size': int(s.get('size') or 0),
            'sha256': (s.get('sha') or '')[:16],
            'passages': passage_count_by_sid.get(sid, 0),
            'sections': len(section_set_by_sid.get(sid, ())),
            'outgoing': out_by_path.get(p, 0),
            'incoming': inc_by_path.get(p, 0),
            'warnings': warnings,
            'command': cmd,
        })
        f = folder_agg.setdefault(folder, {
            'name': folder, 'sources': 0, 'prose': 0, 'tabular': 0, 'skipped_twins': 0,
            'unextracted': 0, 'words': 0, 'rows': 0, 'passages': 0,
            'outgoing': 0, 'incoming': 0, 'has_guide': folder in guide_scopes or (folder == 'Root' and 'root' in guide_scopes),
        })
        f['sources'] += 1
        if status == 'ok':
            f['prose'] += 1
        elif status == 'tabular':
            f['tabular'] += 1
        elif status == 'skipped_twin':
            f['skipped_twins'] += 1
        elif status not in ACCOUNTED_STATES:
            f['unextracted'] += 1
        f['words'] += words
        f['rows'] += tinfo['row_count'] if tinfo else 0
        f['passages'] += passage_count_by_sid.get(sid, 0)
        f['outgoing'] += out_by_path.get(p, 0)
        f['incoming'] += inc_by_path.get(p, 0)

    roles_audit = []
    if role is None:
        for rinfo in roles_mod.list_roles(index):
            prev = roles_mod.preview_role(index, rinfo['name'])
            roles_audit.append({
                'name': rinfo['name'],
                'preset': rinfo['preset'],
                'permission': rinfo['permission'],
                'description': rinfo['description'],
                'visibility': rinfo['visibility'],
                'exposure': rinfo['exposure'],
                'guidance': rinfo['guidance'],
                'visible_paths': prev['sources']['visible'],
                'hidden_paths': prev['sources']['hidden'],
                'visible_tables': prev['tables']['visible'],
                'hidden_tables': prev['tables']['hidden'],
                'blocked_joins': prev['tables']['blocked_joins'],
                'blocked_edges_count': prev['blocked_cross_boundary_edges']['count'],
                'blocked_edges': prev['blocked_cross_boundary_edges']['samples'],
                'visible_guides': prev['guides']['visible'],
                'hidden_guides': prev['guides']['hidden'],
                'visible_note_ids': prev['notes']['visible_ids'],
                'hidden_note_ids': prev['notes']['hidden_ids'],
            })

    def short(text):
        return hashlib.sha256(text.encode()).hexdigest()[:16]

    def with_structure(selected):
        hubs, links_ = {}, []
        for node in selected:
            if node['id'].startswith('note-'):
                node['type'] = 'note'
                continue
            node['type'] = 'section' if node['id'].startswith('section-') else 'passage'
            doc, folder = 'doc-' + short(node['path']), 'folder-' + short(node['folder'])
            if doc not in hubs:
                hubs[doc] = dict(id=doc, label=Path(node['path']).name, path=node['path'], line=1, folder=node['folder'],
                                 type='document', command='python atlas.py explore "' + node['path'] + '"')
                if folder not in hubs:
                    target = 'root' if node['folder'] == 'Root' else '"' + node['folder'] + '"'
                    hubs[folder] = dict(id=folder, label=node['folder'], path=node['folder'], line=1, folder=node['folder'],
                                        type='folder', command='python atlas.py explore ' + target)
                links_.append((folder, doc))
            links_.append((doc, node['id']))
        edges_ = [dict(source=a, target=b, kind='struttura', cue='', anchor='', score=0, origin='structure',
                       relation='contains', count=1) for a, b in links_]
        return list(hubs.values()), edges_

    def bounded(nodes, links_, edge_limit, node_limit):
        chosen = links_[:edge_limit]
        active = {e['source'] for e in chosen} | {e['target'] for e in chosen}
        selected = [dict(n) for n in nodes if n['id'] in active]
        selected += [dict(n) for n in nodes if n['id'] not in active][:max(0, node_limit - len(selected))]
        hubs, structure = with_structure(selected)
        return {'nodes': hubs + selected, 'edges': chosen + structure, 'total_nodes': len(nodes), 'total_edges': len(links_)}

    ws_name = index.parent.name if (index.parent / 'atlas.toml').is_file() else index.name
    active_role_meta = (
        {'name': role.name, 'preset': role.preset, 'permission': role.permission,
         'description': role.description, 'export_filtered': True}
        if role is not None else None
    )

    payload = dict(
        schema='synapse-kb-graph-2',
        edition=edition,
        workspace={'name': ws_name, 'edition': edition, 'generated_at': datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')},
        active_role=active_role_meta,
        governance={
            'summary': {
                'total_sources': len(gov_sources),
                'prose_ok': status_counts.get('ok', 0),
                'tabular': status_counts.get('tabular', 0),
                'skipped_twins': status_counts.get('skipped_twin', 0),
                'empty': status_counts.get('vuoto', 0),
                'unextracted': sum(1 for s in gov_sources if not s['accounted']),
                'total_words': total_words,
                'total_rows': total_table_rows,
                'total_passages': len(passages),
                'total_sections': len(sections),
                'total_dependencies': len(rows),
                'total_cross_doc_links': len(doc_edge_agg),
                'total_notes': len(note_summaries),
                'total_tables': len(table_items),
                'total_joins': len(table_joins),
                'total_guides': len(guides_list),
            },
            'folders': sorted(folder_agg.values(), key=lambda f: f['name']),
            'sources': gov_sources,
            'doc_links': doc_links,
            'hygiene': {
                'twins': twins,
                'candidate_notices': candidate_notices,
                'duplicates': duplicates,
                'unextracted': [{'path': s['path'], 'status': s['status'], 'warnings': s['warnings']}
                                for s in gov_sources if not s['accounted']],
            },
            'guides': guides_list,
            'notes': note_summaries,
        },
        graph_analytics=graph_analytics,
        section_graph=section_graph,
        tables={'items': table_items, 'joins': table_joins},
        roles=roles_audit,
        macro=bounded(list(sections.values()) + list(note_nodes.values()), macro_edge_list, 320, 650),
        micro=bounded(list(passages.values()) + list(note_nodes.values()), edges, 450, 950),
        notice='Snapshot and selected candidates, not verified dependencies. Run graph after changes. '
               'Scores and centrality rank graph structure, not factual probability. Folder and document links show storage only.',
    )

    out = Path(output_dir) if output_dir is not None else (index / 'visuals')
    out.mkdir(parents=True, exist_ok=True)
    encoded = json.dumps(payload, ensure_ascii=False, indent=2)
    (out / 'graph.json').write_text(encoded + '\n', encoding='utf-8')
    template = files('atlas_core').joinpath('viewer.html').read_text(encoding='utf-8')
    compact = json.dumps(payload, ensure_ascii=False, separators=(',', ':'))
    safe_json = compact.replace('<', '\\u003c').replace('>', '\\u003e').replace('&', '\\u0026')
    (out / 'graph.html').write_text(template.replace('/*__ATLAS_DATA__*/', safe_json), encoding='utf-8')
    try:
        result = export_vault(out / 'obsidian', payload)
    except (OSError, ValueError) as exc:
        # The Obsidian vault is an optional view: the index, graph.json and graph.html are already
        # written, so a file-system limit here must not fail update. The reason is reported instead.
        result = {'html': str(out / 'graph.html'), 'obsidian': None,
                  'obsidian_error': f'{type(exc).__name__}: {clean(str(exc), 300)}',
                  'macro_edges_shown': sum(e['kind'] != 'struttura' for e in payload['macro']['edges']),
                  'macro_edges_total': payload['macro']['total_edges'],
                  'micro_edges_shown': sum(e['kind'] != 'struttura' for e in payload['micro']['edges']),
                  'micro_edges_total': payload['micro']['total_edges']}
    if role is not None:
        result['role'] = role.name
    if output_dir is not None:
        result['output_dir'] = str(out)
    return result


PALETTE = ['#60a5fa', '#fbbf24', '#f472b6', '#34d399', '#c084fc', '#fb923c', '#22d3ee', '#a3e635', '#f87171', '#94a3b8']


def _file_name(text, limit=80):
    """A name Obsidian and Windows both accept; the readable title stays recognisable."""
    text = re.sub(r'[\\/:*?"<>|#^\[\]\x00-\x1f]+', ' ', text)
    name = re.sub(r'\s+', ' ', text).strip(' .')[:limit].strip(' .') or 'untitled'
    if re.fullmatch(r'(?:CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])(?:\..*)?', name, re.I):
        name = '_' + name
    return name


def _tag(parts):
    cleaned = [re.sub(r'[^\w-]+', '-', part).strip('-') for part in parts]
    return '/'.join(part for part in cleaned if part)


def export_vault(vault, payload):
    """Obsidian vault mirroring the source folders, plus tabular schema notes when tables exist."""
    display_vault = vault
    absolute = str(vault.resolve())
    if os.name == 'nt' and len(absolute.encode('utf-16-le')) // 2 > 220 and not absolute.startswith('\\\\?\\'):
        # Even the fixed manifest/settings names may exceed MAX_PATH under a deep workspace.
        vault = Path('\\\\?\\UNC\\' + absolute[2:] if absolute.startswith('\\\\') else '\\\\?\\' + absolute)
    vault.mkdir(exist_ok=True)
    manifest = vault / '.generated.json'
    previous = set(json.loads(manifest.read_text(encoding='utf-8'))) if manifest.exists() else set()
    data = payload['macro']
    nodes = [n for n in data['nodes'] if n['type'] != 'folder']
    relations = [e for e in data['edges'] if e['kind'] != 'struttura']
    names, taken = {}, {'00_index'}
    root = vault.resolve()

    def reserve(relative, identity):
        # Windows counts UTF-16 code units in the complete path, including the vault.
        # Assign the final name before generating links, and protect existing user notes.
        key = hashlib.sha256(identity.encode('utf-8')).hexdigest()[:12]
        base = relative
        for attempt in count():
            suffix = '' if attempt == 0 else f' {key}' + (f'-{attempt}' if attempt > 1 else '')
            candidate = base + suffix
            if len(str(root / (candidate + '.md')).encode('utf-16-le')) // 2 >= 248:
                candidate = key + (f'-{attempt}' if attempt else '')
            if candidate.casefold() not in taken and (
                    candidate + '.md' in previous or not (vault / (candidate + '.md')).exists()):
                taken.add(candidate.casefold())
                return candidate

    for node in nodes:
        source = PurePosixPath(node['path'])
        folder = [_file_name(part) for part in source.parent.parts]
        if node['type'] == 'note':
            folder, name = ['Notes'], _file_name(f"Note {node['id'][5:]} — {node['label']}")
        elif node['type'] == 'document':
            name = _file_name(source.stem + (f' ({source.suffix[1:]})' if source.suffix else ''))
        else:
            title = node['label'] if node['label'] != node['path'] else 'text'
            name = _file_name(f'{source.stem} — {title}')
        relative = '/'.join(folder + [name])
        names[node['id']] = reserve(relative, node['id'])
    link = lambda ident: f"[[{names[ident]}|{by_id[ident]['label']}]]"
    by_id = {n['id']: n for n in nodes}
    outgoing, incoming, children, parent = defaultdict(list), defaultdict(list), defaultdict(list), {}
    for edge in relations:
        outgoing[edge['source']].append(edge)
        incoming[edge['target']].append(edge)
    for edge in data['edges']:
        if edge['kind'] == 'struttura' and edge['source'] in by_id and edge['target'] in by_id:
            children[edge['source']].append(edge['target'])
            parent[edge['target']] = edge['source']
    generated = []
    for node in nodes:
        tag = 'Notes' if node['type'] == 'note' else _tag(PurePosixPath(node['path']).parent.parts)
        lines = ['---', 'source: ' + json.dumps(node['path'], ensure_ascii=False),
                 'atlas_id: ' + json.dumps(node['id']), 'kind: ' + node['type'],
                 'tags: ' + json.dumps([tag] if tag else [], ensure_ascii=False),
                 'aliases: ' + json.dumps([node['label']], ensure_ascii=False), '---', '# ' + node['label'], '',
                 '`' + node['command'] + '` (run from the workspace)', '']
        if node['id'] in parent:
            lines += ['Document: ' + link(parent[node['id']]), '']
        if node['type'] == 'document':
            lines += ['## Sections', ''] + ['- ' + link(child) for child in children[node['id']]] + ['']
        else:
            lines += ['Candidate links. Read the source before applying a rule.', '', '## Outgoing', '']
            lines += [f"- {link(e['target'])} — {e['kind']} / {e['origin']}: {e['cue']}" for e in outgoing[node['id']]]
            lines += ['', '## Incoming', '']
            lines += [f"- {link(e['source'])} — {e['kind']} / {e['origin']}" for e in incoming[node['id']]]
        target = safe_child(vault, names[node['id']] + '.md')
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text('\n'.join(lines) + '\n', encoding='utf-8')
        generated.append(names[node['id']] + '.md')

    # Add linked schema notes for structured SQLite tables when present (zero impact on prose-only vaults).
    table_items = (payload.get('tables') or {}).get('items') or []
    table_joins = (payload.get('tables') or {}).get('joins') or []
    table_note_paths = {}
    if table_items:
        for t in table_items:
            rel = 'Tables/' + _file_name(t['name'])
            table_note_paths[t['name']] = reserve(rel, 'table:' + t['name'])
        for t in table_items:
            rel = table_note_paths[t['name']]
            t_joins = [j for j in table_joins if j['left_table'] == t['name'] or j['right_table'] == t['name']]
            lines = [
                '---',
                'source: ' + json.dumps(t['source_path'], ensure_ascii=False),
                'kind: table',
                f'rows: {t["rows"]}',
                f'cols: {t["cols"]}',
                'tags: ["Tables"]',
                '---',
                f'# Table: {t["name"]}',
                '',
                f'Source: `{t["source_path"]}` · **{t["rows"]:,}** rows · **{t["cols"]}** columns'
                + (f' · PK: `{", ".join(t["keys"])}`' if t['keys'] else ''),
                '',
                f'`{t["commands"]["schema"]}`',
                f'`{t["commands"]["query"]}`',
                '',
                '## Columns',
                '',
            ]
            for c in t.get('columns', []):
                dist = f'>{c["distinct"]}' if not c.get('distinct_exact', True) else str(c['distinct'])
                lines.append(f'- `{c["name"]}` ({c["type"]}) — distinct {dist}, nulls {c["nulls"]}')
            if t_joins:
                lines += ['', '## Candidate Joins', '']
                for j in t_joins:
                    other = j['right_table'] if j['left_table'] == t['name'] else j['left_table']
                    other_link = f'[[{table_note_paths[other]}|{other}]]' if other in table_note_paths else other
                    lines.append(f'- {other_link} via `{j["left_table"]}.{j["left_col"]} = {j["right_table"]}.{j["right_col"]}` ({j["cardinality"]}, overlap {int(round(j["overlap"] * 100))}%)')
            target = safe_child(vault, rel + '.md')
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text('\n'.join(lines) + '\n', encoding='utf-8')
            generated.append(rel + '.md')

    root = vault.resolve()
    for name in previous - set(generated):
        target = safe_child(vault, name)
        if target.suffix == '.md' and target.is_file():
            target.unlink()
            folder = target.parent
            while folder != root and not any(folder.iterdir()):
                folder.rmdir()
                folder = folder.parent
    folders = sorted({n['folder'] for n in nodes})
    index_lines = ['# Synapse KB graph snapshot', '', payload['notice'], '',
                   f"Showing {len([n for n in nodes if n['type'] in ('section', 'note')])}/{data['total_nodes']} sections and notes, "
                   f"{len(relations)}/{data['total_edges']} relationships"
                   + (f', {len(table_items)} SQLite tables.' if table_items else '.'), '']
    for folder in folders:
        index_lines += ['## ' + folder, ''] + ['- ' + link(n['id']) for n in nodes if n['folder'] == folder and n['type'] in ('document', 'note')] + ['']
    if table_items:
        index_lines += ['## Tables', ''] + [
            f'- [[{table_note_paths[t["name"]]}|{t["name"]}]] ({t["rows"]:,} rows)' for t in table_items
        ] + ['']
    (vault / '00_INDEX.md').write_text('\n'.join(index_lines), encoding='utf-8')
    settings = vault / '.obsidian' / 'graph.json'
    if not settings.exists():
        settings.parent.mkdir(exist_ok=True)
        color_folders = [f for f in folders if f != 'Root'] + (['Tables'] if table_items else [])
        groups = [{'query': 'path:"' + (_file_name(folder) if folder not in ('Notes', 'Tables') else folder) + '"',
                   'color': {'a': 1, 'rgb': int(PALETTE[i % len(PALETTE)][1:], 16)}}
                  for i, folder in enumerate(color_folders)]
        settings.write_text(json.dumps({'colorGroups': groups, 'showTags': False}, indent=2), encoding='utf-8')
    manifest.write_text(json.dumps(generated), encoding='utf-8')
    return {'html': str(display_vault.parent / 'graph.html'), 'obsidian': str(display_vault),
            'macro_edges_shown': len(relations), 'macro_edges_total': payload['macro']['total_edges'],
            'micro_edges_shown': sum(e['kind'] != 'struttura' for e in payload['micro']['edges']),
            'micro_edges_total': payload['micro']['total_edges']}
