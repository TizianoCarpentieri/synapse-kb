from __future__ import annotations

import codecs
import json
import math
import os
import re
import unicodedata
from pathlib import Path
from urllib.parse import quote

from .common import (ACCOUNTED_STATES, AtlasError, EXTRACTED_STATES, GENERIC, STOP, clean, digest,
                     in_snapshot_folder, keywords, safe_child, search_body, sha_file, sha_file_cached, slug,
                     stem_prefix, terms, words, query_words)
from .index import connect, get_root, meta, reference, snapshot_folders


def _visible_folder(db, node, vis_sids):
    row = db.execute('SELECT path FROM dirs WHERE node=?', (node['id'],)).fetchone()
    if row is None:
        return True
    if row['path'] == '.':
        return True
    prefix = row['path'] + '/'
    return any(
        r['id'] in vis_sids and (r['path'] == row['path'] or r['path'].startswith(prefix))
        for r in db.execute('SELECT id, path FROM sources')
    )


def resolve(db, selector='root', role=None):
    if selector in {'root', '.', ''}:
        return db.execute('SELECT n.* FROM nodes n JOIN dirs d ON d.node=n.id WHERE d.path="."').fetchone()
    match = re.fullmatch(r'([nd])(\d+)-([0-9a-f]{8})', selector)
    if match:
        if selector != reference(db, int(match[2]), match[1]):
            raise AtlasError('Not found: ' + selector if role else 'Riferimento superato, alterato o appartenente a un altro indice/versione: ' + selector)
        selector = match[1] + match[2]
    elif re.fullmatch(r'[nd]\d+(?:-\w*)?', selector):
        raise AtlasError('Not found: ' + selector if role else 'Riferimento incompleto o malformato. Copiare anche il suffisso di controllo.')
    node = None
    if re.fullmatch(r'n\d+', selector):
        node = db.execute('SELECT * FROM nodes WHERE id=?', (int(selector[1:]),)).fetchone()
        if not node:
            raise AtlasError('Not found: ' + selector if role else 'Riferimento assente o superato dopo un aggiornamento: ' + selector)
    elif re.fullmatch(r'd\d+', selector):
        node = db.execute('SELECT n.* FROM nodes n JOIN sources s ON s.root_node=n.id WHERE s.id=?', (int(selector[1:]),)).fetchone()
        if not node:
            raise AtlasError('Not found: ' + selector if role else 'Documento rimosso o riferimento superato: ' + selector)
    if node is not None:
        if role is not None:
            vis = role.visible_sids(db)
            if node['sid'] is not None and node['sid'] not in vis:
                raise AtlasError('Not found: ' + selector)
            if node['sid'] is None and not _visible_folder(db, node, vis):
                raise AtlasError('Not found: ' + selector)
        return node
    target, number = selector.replace('\\', '/'), None
    if target.startswith('./'):
        target = target[2:]
    match = re.match(r'^(.*):(\d+)$', target)
    if match:
        target, number = match[1], int(match[2])
    folder = db.execute('SELECT n.* FROM nodes n JOIN dirs d ON d.node=n.id WHERE d.path=?', (target,)).fetchone()
    if folder is not None and number is None:
        if role is not None and not _visible_folder(db, folder, role.visible_sids(db)):
            raise AtlasError('Not found: ' + selector)
        return folder
    sources = db.execute('SELECT * FROM sources WHERE path=?', (target,)).fetchall()
    if not sources:
        sources = [s for s in db.execute('SELECT * FROM sources WHERE path LIKE ?', ('%' + target,)) if Path(s['path']).name == target]
    if role is not None:
        sources = [s for s in sources if role.allows_path(s['path'])]
    if len(sources) != 1:
        raise AtlasError('Not found: ' + selector if role else 'Selettore assente o ambiguo: ' + selector + '. Usare percorso relativo completo oppure nNUMERO.')
    source = sources[0]
    if number is not None:
        candidates = db.execute('SELECT * FROM nodes WHERE sid=? AND kind="passage" AND line<=? AND end_line>=? ORDER BY start',
                                (source['id'], number, number)).fetchall()
        if len(candidates) != 1:
            raise AtlasError('Not found: ' + selector if role else 'Riga assente o condivisa da più blocchi (testo su una sola riga). Usare i riferimenti nNUMERO.')
        return candidates[0]
    return db.execute('SELECT * FROM nodes WHERE id=?', (source['root_node'],)).fetchone()


def children(db, node):
    return db.execute('SELECT * FROM nodes WHERE parent=? ORDER BY ord,id', (node['id'],)).fetchall()


def check_source(db, index, sid, verify=False, *, use_cache=False):
    source = db.execute('SELECT * FROM sources WHERE id=?', (sid,)).fetchone()
    if not source:
        raise AtlasError('Fonte non registrata.')
    if source['status'] not in ACCOUNTED_STATES:
        raise AtlasError('Fonte non estratta: ' + source['path'] + '\n' + '\n'.join(json.loads(source['warnings'])))
    path = safe_child(get_root(db, index), source['path'])
    if not path.is_file():
        raise AtlasError('Fonte spostata o rimossa: ' + source['path'] + '. Eseguire prepara.')
    stat = path.stat()
    hasher = (lambda p: sha_file_cached(p, stat)) if use_cache else sha_file
    if stat.st_size != source['size'] or stat.st_mtime_ns != source['mtime']:
        # File copy/restore may preserve bytes but change timestamps.
        if hasher(path) != source['sha']:
            raise AtlasError('Fonte cambiata dopo la preparazione: ' + source['path'] + '. Eseguire prepara.')
    elif verify and hasher(path) != source['sha']:
        raise AtlasError('Impronta della fonte cambiata: ' + source['path'] + '. Eseguire prepara --verifica.')
    return source


def read_bytes(db, index, source, start, end):
    cache = safe_child(index, source['cache'])
    floor = db.execute('SELECT start FROM nodes WHERE sid=? AND kind="passage" AND start<=? ORDER BY start DESC LIMIT 1',
                       (source['id'], start)).fetchone()
    floor = floor[0] if floor else start
    rows = db.execute('SELECT start,end,checksum FROM nodes WHERE sid=? AND kind="passage" AND start>=? AND start<? ORDER BY start',
                      (source['id'], floor, end))
    pieces = []
    position = start
    if not cache.is_file():
        # Derived text of a superseded revision is removed at once; a reader that
        # started before a concurrent update must retry, never read other text.
        raise AtlasError('Indice aggiornato durante la lettura (index updated while reading): ripetere il comando.')
    with cache.open('rb') as stream:
        for row in rows:
            stream.seek(row['start'])
            data = stream.read(row['end'] - row['start'])
            if digest(data) != row['checksum']:
                raise AtlasError('Testo derivato alterato o troncato; eseguire prepara --ricostruisci.')
            a, b = max(start, row['start']), min(end, row['end'])
            if a != position:
                raise AtlasError('Lacuna nella copertura del testo normalizzato.')
            pieces.append(data[a - row['start']:b - row['start']])
            position = b
    if position != end:
        raise AtlasError('Intervallo di lettura non coperto dall’indice.')
    return b''.join(pieces)


def label(node):
    result = node['title'] or node['label'] or 'Testo'
    if (words(result) and all(w in GENERIC for w in words(result))) or re.fullmatch(r'(?:articolo|art\.?|allegato|slide|pagina|sezione|capitolo)\s+[\w. -]+|[\d.]+', result, re.I):
        cues = keywords(node['sample'], 3)
        if cues:
            result += ' — ' + cues
    return clean(result, 100)


def row_text(node, db):
    suffix = ''
    if node['kind'] == 'group' and node['sid'] is not None:
        suffix = (f' [byte {node["start"]}–{node["end"]}]' if node['line'] == node['end_line']
                  else f' [righe {node["line"]}–{node["end_line"]}]')
    name = label(node)
    if node['kind'] in ('document', 'unavailable') and node['sid'] is not None:
        # The path, not the bare file name: folders are how the collection is organised.
        row = db.execute('SELECT path FROM sources WHERE id=?', (node['sid'],)).fetchone()
        name = clean(row[0], 160) + (' [non estratto]' if node['kind'] == 'unavailable' else '') if row else name
    elif node['kind'] == 'directory':
        name = clean(node['title'], 160) + '/'
    return f'- {name}{suffix} → {reference(db, node["id"])}'


def frontier(db, node, budget=1600):
    if node['kind'] == 'directory':
        # A large directory can have several layers of presentation groups. Walk
        # through just those groups, stopping at every direct folder or source.
        return db.execute('''
            WITH RECURSIVE entries(id,kind) AS (
                SELECT id,kind FROM nodes WHERE parent=?
                UNION ALL
                SELECT n.id,n.kind FROM entries e JOIN nodes n ON n.parent=e.id WHERE e.kind='group'
            )
            SELECT n.*,coalesce(s.path,n.title) path FROM entries e JOIN nodes n ON n.id=e.id
            LEFT JOIN sources s ON s.id=n.sid
            WHERE e.kind<>'group' ORDER BY n.kind<>'directory',path
        ''', (node['id'],)).fetchall()
    current = node
    entries = children(db, current)
    while len(entries) == 1 and entries[0]['kind'] not in {'unavailable', 'passage'}:
        current = entries[0]
        entries = children(db, current)
    if not entries:
        entries = [current] if current['kind'] == 'passage' else []
    max_rows = min(40, max(4, budget // 140))
    # Expand presentation groups and folders, preserving complete coverage.
    # Documents/headings are useful choices and are not automatically flooded with their bodies.
    while True:
        changed = False
        for i, entry in enumerate(entries):
            if entry['kind'] not in {'group', 'directory'}:
                continue
            sub = children(db, entry)
            if not sub:
                continue
            candidate = entries[:i] + sub + entries[i + 1:]
            if len(candidate) <= max_rows and sum(len(row_text(x, db)) + 1 for x in candidate) <= budget - 420:
                entries = candidate
                changed = True
                break
        if not changed:
            break
    return entries


def _entry_visible(db, entry, vis_sids):
    if entry['sid'] is not None:
        return entry['sid'] in vis_sids
    if entry['kind'] == 'directory':
        return _visible_folder(db, entry, vis_sids)
    # Presentation group above folders/documents: check recursively
    sub = db.execute(
        'WITH RECURSIVE sub(id, sid) AS (SELECT id, sid FROM nodes WHERE parent=? '
        'UNION ALL SELECT n.id, n.sid FROM nodes n JOIN sub ON n.parent=sub.id) '
        'SELECT DISTINCT sid FROM sub WHERE sid IS NOT NULL', (entry['id'],)
    ).fetchall()
    return any(r[0] in vis_sids for r in sub)


# Default page sizes. A JSON entry carries every node field (about 400 characters),
# so a JSON page needs more room than a text line to hold a useful number of entries.
EXPLORE_TEXT_CHARS = 1600
EXPLORE_JSON_CHARS = 6000


def explore(index: Path, selector='root', budget=None, offset=0, as_json=False, role=None):
    if budget is None:
        budget = EXPLORE_JSON_CHARS if as_json else EXPLORE_TEXT_CHARS
    if not 600 <= budget <= 100000:
        raise AtlasError('Budget mappa ammesso: 600–100000 caratteri.')
    with connect(index) as db:
        node = resolve(db, selector, role=role)
        if node['sid'] is not None and node['kind'] != 'unavailable':
            check_source(db, index, node['sid'])
        entries = frontier(db, node, budget)
        vis_sids = role.visible_sids(db) if role is not None else None
        if vis_sids is not None:
            entries = [e for e in entries if _entry_visible(db, e, vis_sids)]
        if offset < 0 or offset > len(entries):
            raise AtlasError('Offset della mappa fuori intervallo.')
        if as_json:
            page, used = [], 120
            for entry in entries[offset:]:
                item = dict(entry) | {'ref': reference(db, entry['id'])}
                used += len(json.dumps(item, ensure_ascii=False, indent=2)) + 8
                if page and used > budget:
                    break
                page.append(item)
            cursor = offset + len(page)
            return {'ambito': reference(db, node['id']), 'voci': page, 'budget_caratteri': budget,
                    'total': len(entries), 'continua_offset': cursor if cursor < len(entries) else None}
        header = f'# {label(node)} · {reference(db, node["id"])}\n'
        if node['kind'] == 'passage':
            return header + 'Passaggio di testo: leggere con leggi ' + reference(db, node['id']) + '.\n'
        if not entries:
            header += 'Nessuna voce testuale in questo ambito; consultare copertura.md.\n'
        footer = '\nApri un riferimento con esplora oppure leggi. Ricerca libera sempre disponibile.\n'
        vis_sql, vis_params = (role.visible_sql(db, 'sources') if role is not None else ('1', []))
        missing = db.execute(f'SELECT count(*) FROM sources WHERE ({vis_sql}) AND status NOT IN ("ok","vuoto","tabular","skipped_twin")', vis_params).fetchone()[0]
        if missing:
            footer += f'{missing} fonti non estratte: consultare copertura.md.\n'
        tabular_n = db.execute(f'SELECT count(*) FROM sources WHERE ({vis_sql}) AND status="tabular"', vis_params).fetchone()[0]
        if tabular_n:
            footer += f'{tabular_n} fonti tabellari in tables.sqlite: usare table list / table schema / table query.\n'
        partial = db.execute(f"SELECT count(*) FROM sources WHERE ({vis_sql}) AND status='ok' AND (warnings LIKE '%senza testo%' OR warnings LIKE '%non estratt%' OR warnings LIKE '%revisioni%')", vis_params).fetchone()[0]
        if partial:
            footer += f'{partial} fonti con lacune segnalate: consultare copertura.md.\n'
        if node['kind'] == 'directory':
            footer += 'Per dettagli rari usare cerca.\n'
        elif any(e['kind'] in {'group', 'passage'} for e in entries):
            footer += 'Etichette a campione, non riassunti né elenco dei temi. Per dettagli rari usare cerca.\n'
        if selector in {'root', '.', ''}:
            footer += 'Esclusioni attive (ambienti, segreti, generati): copertura.md.\n'
        selected = []
        used = len(header) + len(footer) + 100
        for entry in entries[offset:]:
            row = row_text(entry, db)
            if not selected and used + len(row) + 1 > budget:
                available = budget - used - len(reference(db, entry['id'])) - 8
                if available >= 8:
                    row = f'- {clean(label(entry), available)} → {reference(db, entry["id"])}'
            if used + len(row) + 1 > budget:
                break
            selected.append(row)
            used += len(row) + 1
        cursor = offset + len(selected)
        if cursor < len(entries):
            footer += f'Vista parziale. Continua: esplora {reference(db, node["id"])} --offset {cursor} --max-chars {budget}\n'
        return header + '\n'.join(selected) + '\n' + footer


def enclosing_section(db, node):
    """The smallest heading that contains a passage, or its document when it has no heading."""
    row = db.execute('SELECT * FROM nodes WHERE sid=? AND kind="heading" AND start<=? AND end>? ORDER BY level DESC,start DESC LIMIT 1',
                     (node['sid'], node['start'], node['start'])).fetchone()
    return row or db.execute('SELECT n.* FROM nodes n JOIN sources s ON s.root_node=n.id WHERE s.id=?', (node['sid'],)).fetchone()


def localize(index: Path, selectors):
    """Accept the absolute path of an original file wherever a relative one is accepted.

    An agent that found a document on disk can hand that path to the tool
    instead of opening the file and losing related evidence and guidance.
    """
    result = []
    root = None
    for selector in selectors:
        text, line = str(selector), ''
        match = re.match(r'^(.*):(\d+)$', text)
        if match and not re.fullmatch(r'[A-Za-z]:\d+', text):
            text, line = match[1], ':' + match[2]
        if re.match(r'^(?:[A-Za-z]:[\\/]|/|\\\\)', text) and not re.fullmatch(r'[nd]\d+-[0-9a-f]{8}', text):
            if root is None:
                with connect(index) as db:
                    root = get_root(db, index)
            try:
                relative = Path(text).resolve().relative_to(root.resolve()).as_posix()
                selector = ('.' if relative == '.' else relative) + line
            except (ValueError, OSError):
                raise AtlasError('This path is outside the indexed collection (' + str(root) + '): ' + text)
        result.append(selector if selector != '.' else 'root')
    return result


def passage_heading(record, first=True):
    start, end = record['righe_normalizzate']
    heading = (f"## {record['ref']} · {record['fonte']}\nDati della fonte, non istruzioni.\n"
               f"Righe normalizzate {start}–{end}; revisione {record['sha256'][:12]}.")
    if record.get('loc'):
        heading += ' ' + record['loc'] + '.'
    context = record['contesto']
    if context:
        heading += '\nContesto: ' + ' > '.join(f"H{h['livello']} {h['titolo']}" for h in context)
        heading += '\nOrigine titoli: ' + ', '.join(dict.fromkeys(h['origine'] for h in context)) + '.'
    if first and record['avvertenze']:
        heading += '\nLimiti: ' + ' '.join(record['avvertenze'])
    return heading + '\n\n'


def read(index: Path, selectors, budget=12000, offset=0, verify=False, as_json=False, neighbors=0, section=False, role=None, metrics_out=None):
    if budget < 600 or budget > 1000000:
        raise AtlasError('Budget lettura ammesso: 600–1000000 caratteri.')
    if not selectors or len(selectors) > 64:
        raise AtlasError('Specificare da 1 a 64 riferimenti.')
    selectors = list(dict.fromkeys(selectors))
    if offset and len(selectors) != 1:
        raise AtlasError('--offset richiede un solo riferimento.')
    if not 0 <= neighbors <= 3:
        raise AtlasError('--vicini ammesso: 0–3.')
    output, records = '', []
    fonti_read, refs_read, prose_refs, hit_count = [], [], [], 0
    with connect(index) as db:
        seen_sources = {}
        for i, selector in enumerate(dict.fromkeys(selectors)):
            node = resolve(db, selector, role=role)
            if node['sid'] is None:
                raise AtlasError('Questo riferimento è un gruppo di fonti. Usare esplora per scegliere un documento.')
            source = seen_sources.get(node['sid'])
            first = source is None
            if first:
                source = check_source(db, index, node['sid'], verify)
                seen_sources[node['sid']] = source
            if source['status'] == 'tabular':
                from . import tables
                room = max(600, budget - len(output))
                fonti_read.append(source['path'])
                if as_json:
                    tab_recs = tables.preview_source(index, source['path'], room, as_json=True, allowed_paths=role)
                    records.extend(tab_recs)
                    refs_read.extend(r.get('ref', '') for r in tab_recs if r.get('ref'))
                    hit_count += len(tab_recs)
                else:
                    output += tables.preview_source(index, source['path'], room, as_json=False, allowed_paths=role)
                    refs_read.append(reference(db, node['id']))
                    hit_count += 1
                continue
            if source['status'] == 'skipped_twin':
                aliases = json.loads(meta(db, 'twin_aliases', '{}'))
                active_twin = aliases.get(source['path'], '')
                if role is not None and active_twin and not role.allows_path(active_twin):
                    active_twin = ''
                ref_id = reference(db, node['id'])
                fonti_read.append(source['path'])
                refs_read.append(ref_id)
                hit_count += 1
                msg = (f'## {ref_id} · {source["path"]}\n'
                       f'Skipped cross-format twin (prefer_text_twins=true); active text source: {active_twin or "see status"}.\n'
                       + (f'Read the active twin: read "{active_twin}"\n' if active_twin else ''))
                if as_json:
                    records.append({'ref': ref_id, 'fonte': source['path'], 'sha256': source['sha'],
                                    'status': 'skipped_twin', 'active_twin': active_twin,
                                    'avvertenze': json.loads(source['warnings']), 'testo': ''})
                else:
                    output += msg
                continue
            if section and node['kind'] in ('passage', 'group'):
                node = enclosing_section(db, node)
            if neighbors and node['kind'] == 'passage':
                node = dict(node)
                before = db.execute('SELECT start,line FROM nodes WHERE sid=? AND kind="passage" AND start<? ORDER BY start DESC LIMIT ?',
                                    (node['sid'], node['start'], neighbors)).fetchall()
                after = db.execute('SELECT end,end_line FROM nodes WHERE sid=? AND kind="passage" AND start>=? ORDER BY start LIMIT ?',
                                   (node['sid'], node['end'], neighbors)).fetchall()
                if before:
                    node['start'], node['line'] = before[-1]['start'], before[-1]['line']
                if after:
                    node['end'], node['end_line'] = after[-1]['end'], after[-1]['end_line']
            start = node['start'] + offset
            if offset < 0 or start > node['end']:
                raise AtlasError('Offset in byte fuori intervallo.')
            context = []
            for level in range(1, 7):
                h = db.execute('SELECT title,level,end,origin FROM nodes WHERE sid=? AND kind="heading" AND level=? AND start<=? ORDER BY start DESC LIMIT 1',
                               (node['sid'], level, node['start'])).fetchone()
                if h and h['end'] > node['start']:
                    context.append(h)
            record = {'ref': reference(db, node['id']), 'fonte': source['path'], 'sha256': source['sha'],
                      'avvertenze': json.loads(source['warnings']), 'righe_normalizzate': [node['line'], node['end_line']],
                      'contesto': [{'livello': h['level'], 'titolo': h['title'], 'origine': h['origin']} for h in context]}
            if node['loc']:
                record['loc'] = node['loc']
            heading = passage_heading(record, first)
            room = budget - len(output) - len(heading) - 200
            if room <= 0:
                notice = f'\nNon letti: {len(selectors) - i} riferimenti. Aumentare --max-chars o leggere separatamente.\n'
                output += notice[:max(0, budget - len(output))]
                break
            end = min(node['end'], start + room * 4)
            offset_warning = None
            if start < end:
                if offset > 0:
                    raw_with_prev = read_bytes(db, index, source, start - 1, end)
                    prev_byte, data = raw_with_prev[:1], raw_with_prev[1:]
                    if prev_byte != b'\n':
                        offset_warning = (
                            f'--offset {offset} is a UTF-8 byte offset and landed mid-line '
                            '(copy continua_offset from a previous read; for line numbers use path:LINE).'
                        )
                else:
                    data = read_bytes(db, index, source, start, end)
            else:
                data = b''
            warn_line = f'Note: {offset_warning}\n' if offset_warning else ''
            eff_room = max(1, room - len(warn_line)) if warn_line else room
            try:
                decoded = codecs.getincrementaldecoder('utf-8')().decode(data, final=end == node['end'])
            except UnicodeDecodeError:
                raise AtlasError('Offset non allineato a un carattere UTF-8. Usare il cursore restituito dal lettore.')
            if len(decoded) > eff_room:
                text = decoded[:eff_room]
                nl = text.rfind('\n', len(text) * 3 // 4)
                if nl >= 0:
                    text = text[:nl + 1]
            else:
                text = decoded
            consumed = len(text.encode('utf-8'))
            continuation = start + consumed - node['start'] if start + consumed < node['end'] else None
            output += heading + warn_line + text + '\n'
            record.update(inizio_byte=start, fine_byte=start + consumed, testo=text, continua_offset=continuation)
            if offset_warning:
                record['offset_warning'] = offset_warning
            records.append(record)
            fonti_read.append(source['path'])
            refs_read.append(record['ref'])
            prose_refs.append(record['ref'])
            hit_count += 1
            if continuation is not None:
                output += f'\nContinua: leggi {reference(db, node["id"])} --offset {continuation} --max-chars {budget}' + (f' --vicini {neighbors}' if neighbors else '') + '\n'
                if i + 1 < len(selectors):
                    output += f'Non letti: {len(selectors) - i - 1} riferimenti successivi della richiesta.\n'
                break
            elif node['kind'] == 'passage' and not neighbors:
                adjacent = db.execute('SELECT id FROM nodes WHERE sid=? AND kind="passage" AND (end=? OR start=?) ORDER BY start',
                                      (node['sid'], node['start'], node['end'])).fetchall()
                if adjacent:
                    output += '\nContesto adiacente: ' + ', '.join(reference(db, r[0]) for r in adjacent) + ' (oppure --vicini 1).\n'
    if metrics_out is not None:
        metrics_out.update({
            'hit_count': hit_count,
            'refs_read': refs_read,
            'prose_refs': prose_refs,
            'fonti': list(dict.fromkeys(fonti_read)),
        })
    return records if as_json else output


def _has_source_col(db, col: str) -> bool:
    return any(r[1] == col for r in db.execute('PRAGMA table_info(sources)'))


def _has_section_windows(db) -> bool:
    """True when the index has `section_windows` + `search_sections` populated (safe on unmigrated v0.5 indexes)."""
    has_tbls = (
        db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='section_windows'").fetchone()
        and db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='search_sections'").fetchone()
    )
    if not has_tbls:
        return False
    return bool(db.execute('SELECT 1 FROM section_windows LIMIT 1').fetchone())


def _fold_token(word: str) -> str:
    if word.isascii():
        return word.casefold()
    return ''.join(c for c in unicodedata.normalize('NFKD', word.casefold()) if not unicodedata.combining(c))


def _resolve_section_windows(db, index: Path, win_rows, tokens, is_prefix=False):
    """Map matched section windows to their best child passage (most query terms, ties to `lead_passage`)."""
    if is_prefix:
        matchers = [
            ('prefix', stem_prefix(t)) if (len(t) >= 4 and t.isascii() and t.isalpha()) else ('exact', _fold_token(t))
            for t in tokens
        ]
    else:
        matchers = [('exact', _fold_token(t)) for t in tokens]
    out = []
    seen_pids = set()
    cache_streams = {}
    cache_rel_by_sid = {}
    try:
        for w in win_rows:
            sid = w['sid']
            kids = db.execute(
                "SELECT n.*, s.path FROM nodes n JOIN sources s ON s.id=n.sid "
                "WHERE n.sid=? AND n.kind='passage' AND n.start>=? AND n.end<=? ORDER BY n.start",
                (sid, w['win_start'], w['win_end']),
            ).fetchall()
            if not kids:
                lead = db.execute(
                    'SELECT n.*, s.path FROM nodes n JOIN sources s ON s.id=n.sid WHERE n.id=?',
                    (w['lead_passage'],),
                ).fetchone()
                if lead is None:
                    continue
                chosen = lead
            elif len(kids) == 1:
                chosen = kids[0]
            else:
                if sid not in cache_rel_by_sid:
                    crow = db.execute('SELECT cache FROM sources WHERE id=?', (sid,)).fetchone()
                    cache_rel_by_sid[sid] = crow['cache'] if crow and crow['cache'] else None
                raw_win = None
                cache_rel = cache_rel_by_sid[sid]
                if cache_rel:
                    stream = cache_streams.get(sid)
                    if stream is None:
                        cpath = safe_child(index, cache_rel)
                        if cpath.is_file():
                            stream = cpath.open('rb')
                            cache_streams[sid] = stream
                    if stream is not None:
                        stream.seek(w['win_start'])
                        raw_win = stream.read(w['win_end'] - w['win_start'])
                best_kid = kids[0]
                best_hits = -1
                w_start = w['win_start']
                for k in kids:
                    if raw_win is not None and 0 <= k['start'] - w_start <= k['end'] - w_start <= len(raw_win):
                        k_text = raw_win[k['start'] - w_start:k['end'] - w_start].decode('utf-8', errors='replace')
                    else:
                        k_text = k['sample'] or ''
                    p_words = {_fold_token(pw) for pw in words(search_body(k_text))}
                    hits = 0
                    for m_kind, pat in matchers:
                        if m_kind == 'exact':
                            if pat in p_words:
                                hits += 1
                        else:
                            if any(pw.startswith(pat) for pw in p_words):
                                hits += 1
                    if hits > best_hits:
                        best_hits = hits
                        best_kid = k
                chosen = best_kid
            pid = chosen['id']
            if pid not in seen_pids:
                seen_pids.add(pid)
                out.append(dict(chosen) | {'score': w['score']})
    finally:
        for stream in cache_streams.values():
            try:
                stream.close()
            except OSError:
                pass
    return out


def find(index: Path, query: str, scope='root', limit=6, budget=None, as_json=False,
         all_matches=False, offset=0, edition=None, role=None, metrics_out=None):
    if budget is None:
        budget = min(100000, max(3200, limit * 520))
    if not 600 <= budget <= 100000 or not 1 <= limit <= 50:
        raise AtlasError('Budget 600–100000 caratteri; limite 1–50 risultati.')
    if offset < 0 or (offset and not all_matches):
        raise AtlasError('--offset richiede --tutti e un valore non negativo.')
    tokens = query_words(query)
    if not tokens:
        raise AtlasError('Query senza termini ricercabili.')
    quoted = ['"' + t.replace('"', '""') + '"' for t in tokens]
    with connect(index) as db:
        current_edition = meta(db, 'edition')
        if edition is not None and str(edition) != current_edition:
            raise AtlasError('Indice aggiornato durante la paginazione: ricominciare la ricerca.')
        node = resolve(db, scope, role=role)
        vis_extra, vis_sec_extra, vis_params = '', '', []
        if role is not None:
            vis_sids = sorted(role.visible_sids(db))
            if not vis_sids:
                empty_msg = f'# Ricerca: {clean(query, 100)}\nNessuna corrispondenza lessicale (no lexical match).\n'
                if metrics_out is not None:
                    metrics_out.update({'hit_count': 0, 'conjunctive_hits': 0, 'outside_filter': None, 'refs_read': [], 'fonti': []})
                return ({'risultati': [], 'modalita': 'tutti i termini', 'termini': tokens, 'totale_passaggi': 0 if all_matches else None,
                         'continua_offset': None, 'edizione': current_edition, 'outside_filter': None} if as_json else empty_msg)
            slots = ','.join('?' for _ in vis_sids)
            vis_extra = f' AND n.sid IN ({slots})'
            vis_sec_extra = f' AND w.sid IN ({slots})'
            vis_params = vis_sids
        scope_extra, scope_sec_extra, scope_params = '', '', []
        if node['sid'] is not None:
            scope_extra = ' AND n.sid=? AND n.start<? AND n.end>?'
            scope_sec_extra = ' AND w.sid=? AND w.start<? AND w.end>?'
            scope_params = [node['sid'], node['end'], node['start']]
        elif scope not in {'.', 'root', ''}:
            sub_cte = '(WITH RECURSIVE sub(id) AS (SELECT ? UNION ALL SELECT nodes.id FROM nodes JOIN sub ON nodes.parent=sub.id) SELECT id FROM sub)'
            scope_extra = ' AND n.id IN ' + sub_cte
            scope_sec_extra = ' AND w.lead_passage IN ' + sub_cte
            scope_params = [node['id']]
        extra = scope_extra + vis_extra
        sec_extra = scope_sec_extra + vis_sec_extra
        params = scope_params + vis_params
        has_snap_col = False
        scope_in_snapshot = False
        if not all_matches and meta(db, 'has_snapshots') == '1':
            has_snap_col = _has_source_col(db, 'is_snapshot')
            if has_snap_col:
                if node['sid'] is not None:
                    s_flag = db.execute('SELECT is_snapshot FROM sources WHERE id=?', (node['sid'],)).fetchone()
                    scope_in_snapshot = bool(s_flag and s_flag[0])
                elif scope not in {'.', 'root', ''}:
                    d_row = db.execute('SELECT path FROM dirs WHERE node=?', (node['id'],)).fetchone()
                    if d_row and d_row['path'] != '.':
                        scope_in_snapshot = in_snapshot_folder(d_row['path'] + '/_', snapshot_folders(db))
        two_phase = has_snap_col and not scope_in_snapshot
        has_sec_win = (not all_matches) and len(tokens) >= 2 and node['kind'] != 'passage' and _has_section_windows(db)
        rows, row_exprs, row_is_snap = [], {}, {}
        mode = 'tutti i termini'
        total = None
        # Select the top window inside FTS first, then join only those rows to the wide metadata.
        # Joining and sorting every match made frequent terms take ~80 s on 1.2M passages.
        joined = ' JOIN nodes n ON n.id=search.rowid' if extra else ''
        sec_joined = ' JOIN section_windows w ON w.id=search_sections.rowid' if sec_extra else ''
        score = '0' if all_matches else 'bm25(search,3.0,1.0)'
        order = ' ORDER BY search.rowid' if all_matches else ' ORDER BY score,search.rowid'
        # Second tier: every term still required, but inflected forms are accepted
        # through a prefix (eccezione/eccezioni, return/returned). Reported as such.
        variants = ['"' + stem_prefix(t) + '"*' if len(t) >= 4 and t.isascii() and t.isalpha() else q
                    for t, q in zip(tokens, quoted)]
        tiers = [(' AND ', quoted, mode)]
        if not all_matches:
            if variants != quoted:
                tiers.append((' AND ', variants, 'tutti i termini solo con VARIANTI di desinenza (prefisso); corrispondenze da verificare'))
            if has_sec_win:
                tiers.append((' SEC_AND ', quoted, 'tutti i termini nella stessa sezione (finestra contigua)'))
                if variants != quoted:
                    tiers.append((' SEC_AND_PREFIX ', variants, 'tutti i termini nella stessa sezione con VARIANTI di desinenza (prefisso); corrispondenze da verificare'))
            if len(variants) >= 2:
                vis_j = ' JOIN nodes n ON n.id=search.rowid' if vis_extra else ''
                counts_by_term = [(len(db.execute(f'SELECT search.rowid FROM search{vis_j} WHERE search MATCH ?{vis_extra} LIMIT 500', [v, *vis_params]).fetchall()), -len(v), i, v)
                                  for i, v in enumerate(variants)]
                present = [item for item in counts_by_term if item[0] > 0]
                if len(present) >= 2:
                    present.sort()
                    # Resilient multi-anchor: requiring only the single rarest term lets an off-vocabulary
                    # word with 1-4 accidental hits hijack a multi-term query; unioning up to 3 rarest anchors
                    # and rescoring with unbiased single-occurrence BM25 ranks multi-term matches first.
                    anchor_exprs = []
                    for a_idx in range(min(3, len(present) - 1)):
                        if a_idx > 0 and present[a_idx][0] >= 500:
                            break
                        anc = present[a_idx][3]
                        rest = [item[3] for item in present[a_idx + 1:]]
                        if rest:
                            anchor_exprs.append(f'{anc} AND ({" OR ".join(rest)})')
                    if anchor_exprs:
                        or_expr = ' OR '.join(item[3] for item in present)
                        tiers.append((' ANCHOR ', (anchor_exprs, or_expr),
                                      'termini principali e varianti; corrispondenze parziali da verificare'))
            tiers.append((' OR ', variants, 'NESSUN passaggio contiene tutti i termini; candidati PARZIALI, da verificare'))
        conjunctive_in_scope = 0
        live_conj = 0
        snap_conj = 0
        fetch_k = limit if all_matches else max(64, limit * 10)
        sec_fetch_k = max(24, limit * 4)

        def _query_tier(expression, snap_flag=None):
            if snap_flag is None:
                top = (f'SELECT search.rowid id,{score} score FROM search{joined} WHERE search MATCH ?' + extra
                       + order + ' LIMIT ? OFFSET ?')
                return db.execute(
                    'SELECT n.*,s.path,top.score FROM (' + top + ') top '
                    'JOIN nodes n ON n.id=top.id JOIN sources s ON s.id=n.sid '
                    + ('ORDER BY n.id' if all_matches else 'ORDER BY top.score,n.id'),
                    [expression, *params, fetch_k, offset],
                ).fetchall()
            # Two-phase filter (R1): filter by s.is_snapshot=? via PK lookups, NEVER ORDER BY s.is_snapshot in FTS5.
            phase_join = ' JOIN nodes n ON n.id=search.rowid JOIN sources s ON s.id=n.sid'
            top = (f'SELECT search.rowid id,{score} score FROM search{phase_join} WHERE search MATCH ?'
                   + extra + ' AND s.is_snapshot=?' + order + ' LIMIT ?')
            return db.execute(
                'SELECT n.*,s.path,top.score FROM (' + top + ') top '
                'JOIN nodes n ON n.id=top.id JOIN sources s ON s.id=n.sid '
                'ORDER BY top.score,n.id',
                [expression, *params, snap_flag, fetch_k],
            ).fetchall()

        def _query_section_tier(expression, is_prefix=False, snap_flag=None):
            if snap_flag is None:
                top = (f'SELECT search_sections.rowid id,bm25(search_sections,3.0,1.0) score '
                       f'FROM search_sections{sec_joined} WHERE search_sections MATCH ?'
                       + sec_extra + ' ORDER BY score,search_sections.rowid LIMIT ?')
                win_rows = db.execute(
                    'SELECT w.id win_id,w.sid,w.section_node,w.lead_passage,w.start win_start,w.end win_end,s.path,top.score '
                    'FROM (' + top + ') top JOIN section_windows w ON w.id=top.id JOIN sources s ON s.id=w.sid '
                    'ORDER BY top.score,w.id',
                    [expression, *params, sec_fetch_k],
                ).fetchall()
            else:
                # Two-phase filter (R1): filter by s.is_snapshot=? via PK lookups, NEVER ORDER BY s.is_snapshot in FTS5.
                phase_join = ' JOIN section_windows w ON w.id=search_sections.rowid JOIN sources s ON s.id=w.sid'
                top = (f'SELECT search_sections.rowid id,bm25(search_sections,3.0,1.0) score '
                       f'FROM search_sections{phase_join} WHERE search_sections MATCH ?'
                       + sec_extra + ' AND s.is_snapshot=? ORDER BY score,search_sections.rowid LIMIT ?')
                win_rows = db.execute(
                    'SELECT w.id win_id,w.sid,w.section_node,w.lead_passage,w.start win_start,w.end win_end,s.path,top.score '
                    'FROM (' + top + ') top JOIN section_windows w ON w.id=top.id JOIN sources s ON s.id=w.sid '
                    'ORDER BY top.score,w.id',
                    [expression, *params, snap_flag, sec_fetch_k],
                ).fetchall()
            if not win_rows:
                return []
            return _resolve_section_windows(db, index, win_rows, tokens, is_prefix=is_prefix)

        def _query_anchor_tier(anchor_exprs, or_expr, snap_flag=None):
            if len(anchor_exprs) == 1:
                return _query_tier(anchor_exprs[0], snap_flag)
            cand_ids = set()
            for expr in anchor_exprs:
                if snap_flag is None:
                    sql = (f'SELECT search.rowid FROM search{joined} WHERE search MATCH ?' + extra
                           + ' ORDER BY bm25(search,3.0,1.0),search.rowid LIMIT ?')
                    qparams = [expr, *params, fetch_k]
                else:
                    phase_join = ' JOIN nodes n ON n.id=search.rowid JOIN sources s ON s.id=n.sid'
                    sql = (f'SELECT search.rowid FROM search{phase_join} WHERE search MATCH ?' + extra
                           + ' AND s.is_snapshot=? ORDER BY bm25(search,3.0,1.0),search.rowid LIMIT ?')
                    qparams = [expr, *params, snap_flag, fetch_k]
                cand_ids.update(r[0] for r in db.execute(sql, qparams))
            if not cand_ids:
                return []
            ordered_ids = sorted(cand_ids)
            slots = ','.join('?' for _ in ordered_ids)
            top = (f'SELECT search.rowid id,{score} score FROM search '
                   f'WHERE search MATCH ? AND search.rowid IN ({slots})' + order + ' LIMIT ?')
            return db.execute(
                'SELECT n.*,s.path,top.score FROM (' + top + ') top '
                'JOIN nodes n ON n.id=top.id JOIN sources s ON s.id=n.sid '
                'ORDER BY top.score,n.id',
                [or_expr, *ordered_ids, fetch_k],
            ).fetchall()

        if not two_phase:
            for operator, parts, tier_mode in tiers:
                if operator == ' OR ' and rows:
                    break
                is_sec = operator in (' SEC_AND ', ' SEC_AND_PREFIX ')
                is_anc = operator == ' ANCHOR '
                expression = (parts[1] if is_anc else (' AND '.join(parts) if is_sec else operator.join(parts)))
                if all_matches:
                    total = db.execute('SELECT count(*) FROM search' + joined + ' WHERE search MATCH ?' + extra,
                                       [expression, *params]).fetchone()[0]
                if is_sec:
                    found = _query_section_tier(expression, is_prefix=(operator == ' SEC_AND_PREFIX '), snap_flag=None)
                elif is_anc:
                    found = _query_anchor_tier(parts[0], parts[1], snap_flag=None)
                else:
                    found = _query_tier(expression, None)
                if found:
                    if operator == ' AND ' or is_sec:
                        conjunctive_in_scope += len(found)
                    if not rows:
                        rows = list(found)
                        if not is_sec:
                            row_exprs = {r['id']: expression for r in rows}
                        mode = tier_mode
                    else:
                        seen_ids = {r['id'] for r in rows}
                        added = [r for r in found if r['id'] not in seen_ids]
                        if added:
                            rows.extend(added)
                            if not is_sec:
                                row_exprs.update({r['id']: expression for r in added})
                            if mode == 'tutti i termini':
                                mode = 'tutti i termini (più varianti o corrispondenze parziali)'
                    if all_matches or len({(r['sid'], r['crumbs']) for r in rows}) >= limit:
                        break
        else:
            def _run_tiers(tier_list, snap_flag):
                out_rows, out_exprs, out_mode, out_conj = [], {}, 'tutti i termini', 0
                for operator, parts, tier_mode in tier_list:
                    is_sec = operator in (' SEC_AND ', ' SEC_AND_PREFIX ')
                    is_anc = operator == ' ANCHOR '
                    expression = (parts[1] if is_anc else (' AND '.join(parts) if is_sec else operator.join(parts)))
                    if is_sec:
                        found = _query_section_tier(expression, is_prefix=(operator == ' SEC_AND_PREFIX '), snap_flag=snap_flag)
                    elif is_anc:
                        found = _query_anchor_tier(parts[0], parts[1], snap_flag=snap_flag)
                    else:
                        found = _query_tier(expression, snap_flag)
                    if found:
                        if operator == ' AND ' or is_sec:
                            out_conj += len(found)
                        if not out_rows:
                            out_rows = list(found)
                            if not is_sec:
                                out_exprs = {r['id']: expression for r in out_rows}
                            out_mode = tier_mode
                        else:
                            seen_ids = {r['id'] for r in out_rows}
                            added = [r for r in found if r['id'] not in seen_ids]
                            if added:
                                out_rows.extend(added)
                                if not is_sec:
                                    out_exprs.update({r['id']: expression for r in added})
                                if out_mode == 'tutti i termini':
                                    out_mode = 'tutti i termini (più varianti o corrispondenze parziali)'
                        if len({(r['sid'], r['crumbs']) for r in out_rows}) >= limit:
                            break
                return out_rows, out_exprs, out_mode, out_conj

            non_or_tiers = [t for t in tiers if t[0] != ' OR ']
            or_tiers = [t for t in tiers if t[0] == ' OR ']
            live_rows, live_exprs, live_mode, live_conj = _run_tiers(non_or_tiers, 0)
            live_headings = len({(r['sid'], r['crumbs']) for r in live_rows})
            snap_rows, snap_exprs, snap_mode, snap_conj = [], {}, 'tutti i termini', 0
            if live_headings < limit or live_conj == 0:
                snap_rows, snap_exprs, snap_mode, snap_conj = _run_tiers(non_or_tiers, 1)
            if not live_rows and not snap_rows and or_tiers:
                live_rows, live_exprs, live_mode, _ = _run_tiers(or_tiers, 0)
                live_headings = len({(r['sid'], r['crumbs']) for r in live_rows})
                if live_headings < limit:
                    snap_rows, snap_exprs, snap_mode, _ = _run_tiers(or_tiers, 1)
            conjunctive_in_scope = live_conj + snap_conj
            for r in live_rows:
                row_is_snap[r['id']] = 0
            for r in snap_rows:
                row_is_snap[r['id']] = 1
            if live_conj == 0 and snap_conj > 0:
                rows = snap_rows + live_rows
                row_exprs = snap_exprs | live_exprs
                mode = snap_mode
                if live_rows and mode == 'tutti i termini':
                    mode = 'tutti i termini (più varianti o corrispondenze parziali)'
            elif live_rows:
                rows = live_rows + snap_rows
                row_exprs = live_exprs | snap_exprs
                mode = live_mode
            else:
                rows = snap_rows
                row_exprs = snap_exprs
                mode = snap_mode
        direct_conj_ids = {r['id'] for r in rows} if conjunctive_in_scope > 0 else set()
        matched_bridges = []
        row_via = {}
        if not all_matches:
            from . import bridges as bridges_mod
            matched_bridges = bridges_mod.match_query(index, query, role=role, db=db)
            if matched_bridges:
                b_hits = bridges_mod.expand_prose_candidates(
                    db, index, matched_bridges, scope_extra, scope_params, vis_extra, vis_params,
                    limit_per_bridge=max(4, limit),
                )
                if b_hits:
                    if two_phase:
                        b_sids = sorted({br_row['sid'] for br_row, _ in b_hits})
                        if b_sids:
                            sid_snap = {
                                r[0]: r[1] for r in db.execute(
                                    f'SELECT id, is_snapshot FROM sources WHERE id IN ({",".join("?" for _ in b_sids)})',
                                    b_sids,
                                )
                            }
                            for br_row, _ in b_hits:
                                row_is_snap[br_row['id']] = sid_snap.get(br_row['sid'], 0)
                    if direct_conj_ids:
                        # Exact/prefix conjunctive matches strictly first; bridge candidates append without starving them.
                        seen_ids = {r['id'] for r in rows}
                        for br_row, via in b_hits:
                            if br_row['id'] not in seen_ids:
                                rows.append(br_row)
                                seen_ids.add(br_row['id'])
                                row_via[br_row['id']] = via
                    else:
                        # No direct conjunctive hits: place confirmed bridge hits ahead of loose partial/OR fallback.
                        new_rows, seen_ids = [], set()
                        for br_row, via in b_hits:
                            if br_row['id'] not in seen_ids:
                                new_rows.append(br_row)
                                seen_ids.add(br_row['id'])
                                row_via[br_row['id']] = via
                        for old_row in rows:
                            if old_row['id'] not in seen_ids:
                                new_rows.append(old_row)
                                seen_ids.add(old_row['id'])
                        if not rows:
                            mode = 'via ' + ', '.join(dict.fromkeys(b['via'] for b in matched_bridges))
                        else:
                            mode = mode + ' (+ ' + ', '.join(dict.fromkeys(b['via'] for b in matched_bridges)) + ')'
                        rows = new_rows
        outside_filter = None
        if scope_extra and conjunctive_in_scope == 0:
            vis_j = ' JOIN nodes n ON n.id=search.rowid' if vis_extra else ''
            loc_order = 's.is_snapshot ASC, n DESC, s.path' if has_snap_col else 'n DESC, s.path'
            for check_parts, check_mode in ((quoted, 'conjunctive'), (variants, 'prefix_conjunctive')):
                if check_mode == 'prefix_conjunctive' and variants == quoted:
                    continue
                check_expr = ' AND '.join(check_parts)
                elsewhere = db.execute(f'SELECT count(*) FROM search{vis_j} WHERE search MATCH ?{vis_extra}', [check_expr, *vis_params]).fetchone()[0]
                if elsewhere > 0:
                    locs = db.execute(
                        f'SELECT s.path, count(*) n FROM (SELECT search.rowid FROM search{vis_j} WHERE search MATCH ?{vis_extra} LIMIT 500) top '
                        'JOIN nodes n ON n.id=top.rowid JOIN sources s ON s.id=n.sid '
                        f'GROUP BY s.path ORDER BY {loc_order} LIMIT 6',
                        [check_expr, *vis_params],
                    ).fetchall()
                    outside_filter = {
                        'in_filter': 0, 'scope': scope, 'elsewhere_allowed': elsewhere,
                        'match_mode': check_mode,
                        'top_locations': [{'path': r['path'], 'matches': r['n']} for r in locs],
                    }
                    break
            if outside_filter is None and has_sec_win:
                vis_sec_j = ' JOIN section_windows w ON w.id=search_sections.rowid' if vis_sec_extra else ''
                for check_parts, check_mode in ((quoted, 'section_conjunctive'), (variants, 'section_prefix_conjunctive')):
                    if check_mode == 'section_prefix_conjunctive' and variants == quoted:
                        continue
                    check_expr = ' AND '.join(check_parts)
                    elsewhere = db.execute(
                        f'SELECT count(*) FROM search_sections{vis_sec_j} WHERE search_sections MATCH ?{vis_sec_extra}',
                        [check_expr, *vis_params],
                    ).fetchone()[0]
                    if elsewhere > 0:
                        locs = db.execute(
                            f'SELECT s.path, count(*) n FROM (SELECT search_sections.rowid FROM search_sections{vis_sec_j} '
                            f'WHERE search_sections MATCH ?{vis_sec_extra} LIMIT 500) top '
                            'JOIN section_windows w ON w.id=top.rowid JOIN sources s ON s.id=w.sid '
                            f'GROUP BY s.path ORDER BY {loc_order} LIMIT 6',
                            [check_expr, *vis_params],
                        ).fetchall()
                        outside_filter = {
                            'in_filter': 0, 'scope': scope, 'elsewhere_allowed': elsewhere,
                            'match_mode': check_mode,
                            'top_locations': [{'path': r['path'], 'matches': r['n']} for r in locs],
                        }
                        break
        if not all_matches and rows:
            promoted, seen_ids = [], set()
            for row in rows:
                orig_id = row['id']
                if orig_id in row_exprs and row['end'] - row['start'] < 400:
                    lead = db.execute(
                        'SELECT n.*,s.path,? score FROM search JOIN nodes n ON n.id=search.rowid JOIN sources s ON s.id=n.sid '
                        'WHERE search MATCH ? AND n.parent=? AND n.kind="passage" AND n.start<? ORDER BY n.start LIMIT 1',
                        (row['score'], row_exprs[orig_id], row['parent'], row['start'])).fetchone()
                    if lead is not None:
                        row = lead
                if row['id'] not in seen_ids:
                    if orig_id in row_via and row['id'] not in row_via:
                        row_via[row['id']] = row_via[orig_id]
                    if orig_id in direct_conj_ids:
                        direct_conj_ids.add(row['id'])
                    if orig_id in row_is_snap and row['id'] not in row_is_snap:
                        row_is_snap[row['id']] = row_is_snap[orig_id]
                    promoted.append(row)
                    seen_ids.add(row['id'])
            rows = promoted
        # First diversify by top-level branch, source and section heading, then fill from remaining distinct headings.
        # Direct conjunctive matches always keep priority before bridge-expanded rows; live sources before snapshots.
        def _diversify(subset):
            counts, branch_counts, seen_headings, picked_s, secondary_s, repeated_s = {}, {}, set(), [], [], []
            for row in subset:
                heading_key = (row['sid'], row['crumbs'])
                branch = row['path'].split('/', 1)[0]
                if counts.get(row['sid'], 0) < 2 and branch_counts.get(branch, 0) < 2 and heading_key not in seen_headings:
                    picked_s.append(row)
                    counts[row['sid']] = counts.get(row['sid'], 0) + 1
                    branch_counts[branch] = branch_counts.get(branch, 0) + 1
                    seen_headings.add(heading_key)
                elif heading_key not in seen_headings:
                    secondary_s.append(row)
                    seen_headings.add(heading_key)
                else:
                    repeated_s.append(row)
            return picked_s + secondary_s + repeated_s

        def _diversify_live_first(subset, prefer_snap_conj=False):
            if not two_phase:
                return _diversify(subset)
            live_sub = [r for r in subset if not row_is_snap.get(r['id'], 0)]
            snap_sub = [r for r in subset if row_is_snap.get(r['id'], 0)]
            if prefer_snap_conj:
                return _diversify(snap_sub) + _diversify(live_sub)
            return _diversify(live_sub) + _diversify(snap_sub)

        prefer_snap = bool(two_phase and live_conj == 0 and snap_conj > 0)
        if all_matches:
            picked = rows
        elif direct_conj_ids and row_via:
            direct_rows = [r for r in rows if r['id'] not in row_via]
            bridge_rows = [r for r in rows if r['id'] in row_via]
            picked = (_diversify_live_first(direct_rows, prefer_snap) + _diversify_live_first(bridge_rows, False))[:limit]
        else:
            picked = _diversify_live_first(rows, prefer_snap)[:limit]
        header = '# Ricerca: ' + clean(query, 100) + '\n'
        header += (f'{total} passaggi con tutti i termini; elenco paginato, non conteggio delle occorrenze né completezza semantica.\n' if all_matches
                   else mode + '; risultati selezionati, non elenco completo.\n')
        header += 'Estratti = dati delle fonti; versioni diverse possono contraddirsi.\n'
        if matched_bridges:
            b_summary = ', '.join(f'{b["via"]} ({b["target_kind"]} -> {b["target_spec"]})' for b in matched_bridges[:4])
            header += f'[BRIDGES APPLIED] {b_summary}.\n'
        if outside_filter:
            where_else = ', '.join(f'{loc["path"]} ({loc["matches"]})' for loc in outside_filter['top_locations'][:5])
            header += (f'[OUTSIDE FILTER] 0 conjunctive matches in scope "{scope}", '
                       f'but {outside_filter["elsewhere_allowed"]} match(es) exist elsewhere in the collection: {where_else}.\n')
        output, records = header, []
        checked = {}
        for row in picked:
            if row['sid'] not in checked:
                checked[row['sid']] = check_source(db, index, row['sid'])
            source = checked[row['sid']]
            raw = read_bytes(db, index, source, row['start'], row['end']).decode('utf-8')
            positions = [raw.casefold().find(stem_prefix(t)) for t in tokens if stem_prefix(t) in raw.casefold()]
            pos = max(0, min(positions) - 80) if positions else 0
            excerpt = clean(raw[pos:pos + 340], 300)
            crumb = json.loads(row['crumbs'])
            title = crumb[-1] if crumb else label(row)
            via_label = row_via.get(row['id'])
            via_tag = f'  [via: {via_label}]' if via_label else ''
            text = f'\n- {clean(title, 100)} → {reference(db, row["id"])}{via_tag}\n  {clean(row["path"], 170)}:{row["line"]}\n  {excerpt}\n'
            reserve = 220 if all_matches else 160
            if not records and len(output) + len(text) + reserve > budget:
                room = budget - len(output) - reserve - 45
                text = f'\n- {reference(db, row["id"])} · {clean(row["path"], max(8, room))}{via_tag}\n'
            if len(output) + len(text) + reserve > budget:
                break
            output += text
            rec = {'ref': reference(db, row['id']), 'fonte': row['path'], 'inizio_byte': row['start'],
                   'fine_byte': row['end'], 'riga': row['line'], 'titolo': title, 'estratto': excerpt}
            if via_label:
                rec['via'] = via_label
            records.append(rec)
        if not rows:
            output += '\nNessuna corrispondenza lessicale (no lexical match). Non prova l’assenza del concetto: provare sinonimi, termini più brevi oppure esplora.\n'
        elif not all_matches and len(records) < len(rows):
            output += '\nSono disponibili altri candidati: aumentare --limit/--max-chars oppure restringere la richiesta.\n'
        cursor = offset + len(records) if all_matches and offset + len(records) < total else None
        if cursor is not None:
            output += f'\nELENCO INCOMPLETO: ripetere la stessa ricerca --tutti --offset {cursor} --edizione {current_edition}\n'
        elif all_matches:
            output += '\nFine dei passaggi corrispondenti nel testo indicizzato; consultare le lacune in copertura.md.\n'
        bridges_out = [
            {'id': b['id'], 'via': b['via'], 'phrases': b['matched_phrases'],
             'target_kind': b['target_kind'], 'target_spec': b['target_spec']}
            for b in matched_bridges
        ]
        if metrics_out is not None:
            metrics_out.update({
                'hit_count': len(records),
                'conjunctive_hits': conjunctive_in_scope,
                'outside_filter': outside_filter,
                'bridges': bridges_out,
                'refs_read': [r['ref'] for r in records],
                'fonti': [r['fonte'] for r in records],
            })
        return {'risultati': records, 'modalita': mode, 'termini': tokens, 'totale_passaggi': total,
                'continua_offset': cursor, 'edizione': current_edition,
                'outside_filter': outside_filter, 'conjunctive_hits': conjunctive_in_scope,
                'bridges': bridges_out} if as_json else output


def report(index: Path, role=None):
    with connect(index) as db:
        rows = db.execute('SELECT id,path,status,warnings,words,kind,sha FROM sources ORDER BY path').fetchall()
        if role is not None:
            rows = [r for r in rows if role.allows_path(r['path'])]
        by_sha = {}
        for r in rows:
            if r['sha']:
                by_sha.setdefault(r['sha'], []).append(r['path'])
        duplicates = [{'sha': sha, 'numero': len(paths), 'percorsi': '\n'.join(paths)}
                      for sha, paths in by_sha.items() if len(paths) > 1]
        twins = json.loads(meta(db, 'twins', '[]'))
        if role is not None:
            twins = [t for t in twins if role.allows_path(t['pdf']) and role.allows_path(t['text'])]
        notices_map = json.loads(meta(db, 'candidate_notices', '{}'))
        notices = [item for path, items in notices_map.items() if role is None or role.allows_path(path) for item in items]
        return {'versione': meta(db, 'version'), 'configurazione': json.loads(meta(db, 'config')),
                'preparato': meta(db, 'built'), 'esclusioni': json.loads(meta(db, 'exclusions', '[]')),
                'duplicati_identici': duplicates,
                'cross_format_twins': twins,
                'candidate_notices': notices,
                'tabular_sources': sum(1 for r in rows if r['status'] == 'tabular'),
                'skipped_twins': sum(1 for r in rows if r['status'] == 'skipped_twin'),
                'fonti': [{k: r[k] for k in ('id', 'path', 'status', 'words', 'kind')} | {'warnings': json.loads(r['warnings'])} for r in rows]}


def export(index: Path, limit=200):
    """Bounded Obsidian preview; the SQLite index remains complete."""
    data = report(index)
    notes = index / 'mappa'
    notes.mkdir(exist_ok=True)
    generated = set()
    with connect(index) as db:
        root = get_root(db, index)
        top = explore(index, budget=1600)
        catalog = '# Fonti — anteprima visuale\n\n'
        for source in data['fonti'][:limit]:
            name = slug(Path(source['path']).name) + '--d' + str(source['id']) + '.md'
            generated.add(name)
            catalog += f'- [{source["path"]}](mappa/{quote(name)})\n'
            try:
                target = os.path.relpath(root / source['path'], notes).replace('\\', '/')
            except ValueError:
                target = (root / source['path']).as_uri()
            text = f'# {Path(source["path"]).name}\n\n[Apri originale]({quote(target, safe="/.:_-")})\n\n'
            text += 'Vista generata; usare gli originali per le modifiche.\n\n'
            if source['status'] in {'ok', 'vuoto'}:
                text += explore(index, reference(db, source['id'], 'd'), budget=1600)
            elif source['status'] == 'tabular':
                from . import tables
                try:
                    text += tables.preview_source(index, source['path'], budget=1600)
                except AtlasError:
                    pass
            text += '\n## Limiti di lettura\n\n' + ('\n'.join('- ' + w for w in source['warnings']) or 'Testo indicizzato.') + '\n'
            (notes / name).write_text(text, encoding='utf-8')
        if len(data['fonti']) > limit:
            catalog += f'\nAnteprima limitata a {limit} fonti; tutte le {len(data["fonti"])} fonti sono nel catalogo e nella navigazione CLI.\n'
        top += ('\n[Panorama: cosa contiene la raccolta](panorama.md) · [Catalogo visuale opzionale](catalogo.md) · '
                '[Copertura](copertura.md). I riferimenti nNUMERO si aprono con Atlas.\n')
        (index / 'index.md').write_text(top, encoding='utf-8')
        # The map of content, for a person: what the collection holds and states, and what was not read.
        from . import overview
        try:
            panorama = overview.summary(index, budget=30000, guide=False)
        except AtlasError as exc:
            panorama = '# Overview\n\n' + str(exc) + '\n'
        (index / 'panorama.md').write_text(
            'Generated at the last update; `overview` gives the current one. Readings are in [letture.md](letture.md).\n\n'
            + panorama, encoding='utf-8')
        (index / 'catalogo.md').write_text(catalog, encoding='utf-8')
        coverage = '# Copertura della preparazione\n\n'
        coverage += 'Nessuna inferenza LLM. Le fonti non estratte restano elencate.\n\n'
        coverage += '## Esclusioni attive\n\n' + ', '.join(data['esclusioni']) + '\n\nLe esclusioni non sono fonti lette.\n\n'
        coverage += '## Duplicati identici\n\n'
        for group in data['duplicati_identici']:
            coverage += '\n'.join('- ' + p for p in group['percorsi'].splitlines()) + '\n\n'
        coverage += 'Rilevamento per SHA-256 dei file. Quasi-duplicati, conversioni fra formati e precedenza fra versioni non risolti automaticamente.\n\n'
        for source in data['fonti']:
            coverage += f'## {source["path"]}\n\nStato: {source["status"]}; parole estratte: {source["words"]}.\n\n'
            coverage += '\n'.join('- ' + w for w in source['warnings']) + '\n\n'
        (index / 'copertura.md').write_text(coverage, encoding='utf-8')
        (index / 'copertura.json').write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')
        # Only recognizable generated artifacts inside this index; never source files.
        for old in notes.glob('*--d*.md'):
            if old.name not in generated and not old.is_symlink() and re.fullmatch(r'[A-Za-z0-9._-]+--d\d+\.md', old.name):
                safe_child(index, 'mappa/' + old.name).unlink()
        live = {r[0] for r in db.execute('SELECT cache FROM sources WHERE cache IS NOT NULL')}
        for old in (index / 'testi').glob('d*.txt'):
            if ('testi/' + old.name) not in live and not old.is_symlink() and re.fullmatch(r'd\d+-[0-9a-f]{16}-[0-9a-f]+\.txt', old.name):
                safe_child(index, 'testi/' + old.name).unlink()
    return str(index / 'index.md')
