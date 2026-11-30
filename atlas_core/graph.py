"""Local dependency candidates: lexical anchors plus resolved explicit references.
Scores rank candidates; they are not calibrated probabilities or verified rules.
"""
from __future__ import annotations
from array import array
from collections import Counter, defaultdict
import hashlib
import json
import math
from pathlib import Path
import posixpath
import re
import struct
import sys
import tempfile
import time
import unicodedata
from urllib.parse import unquote
import zlib
from .common import AtlasError, DOMAIN_GENERIC, STOP, GENERIC, clean, digest, in_snapshot_folder, json_text, safe_child
from .index import connect, reference, meta, set_meta, snapshot_folders
from .view import read_bytes, check_source
from .memory import ensure_schema, sync_memory
from .relations import CUES, MARKDOWN_LINK, REFERENCE_CUE, analyze, sentence_spans
from .census import FRONT_MATTER_FILES, QUOTES, WIKILINK, Resolver
from . import events

PATTERNS = [(kind, weight, pattern) for kind, _, weight, pattern in CUES]  # 0.1 name, kept for importers
REFERENCE_SCORE = 60.0
# Bumped when edge selection changes. 3: no lexical (heuristic) edge to or from a source in a
# snapshot folder; their explicit links stay. 4: exclude snapshot folders from heuristic phrase
# extraction, df/head_df, live n_passages, and ambiguous explicit-reference collisions; suppress
# reverse snapshot->live injection so adding Backup/ copies leaves live edges invariant.
GRAPH_POLICY_VERSION = '4'
# A link listed in front matter says "related"; one written in a sentence says why.
FRONT_MATTER_SCORE = 30.0
VOLATILE_PATH_RE = re.compile(r'(?:volatile|updates?|appunt|aggiornament|avvis)', re.I)
VOLATILE_SENT_RE = re.compile(r'^\s*(?:note|warning|attention|update|nota bene|attenzione|avviso|aggiornamento)\b', re.I)

_URL_RE = re.compile(r'https?://[^\s)\]<>]+')
_HEX_RE = re.compile(r'\b[0-9a-fA-F]{10,}\b')
_SENT_SPLIT_RE = re.compile(r'[.!?;:|<>\[\]{}()]')
_TOKEN_RE = re.compile(r"[^\W_]+(?:['’][^\W_]+)?")
_TITLE_WORD_RE = re.compile(r"[^\W_]+")
_FILENAME_RE = re.compile(r"[\w./-]+\.[A-Za-z0-9]{2,5}\b")
_SCHEME_RE = re.compile(r'[a-z][a-z0-9+.-]*:', re.I)

# Above this many live passages, stream extracted passage phrases once through an anonymous
# compressed temp file with a 2-hash bytearray Bloom pre-filter so df==1 hapax strings never
# enter the in-memory interning table. Output is mathematically identical to unbounded counting.
_SPILL_THRESHOLD = 2000
_SPILL_CHUNK_PASSAGES = 256
_SPILL_SEP = '\x1f'
_MAY_REFER_CACHE_LIMIT = 16 * 1024 * 1024
_INSERT_BATCH = 4096
_IS_64BIT = sys.maxsize > 2**32


class _Passage:
    __slots__ = ('id', 'sid', 'path', 'start', 'end', 'crumbs', 'section_key', 'may_refer', 'checksum')

    def __init__(self, id, sid, path, start, end, crumbs, section_key, may_refer, checksum):
        self.id = id
        self.sid = sid
        self.path = path
        self.start = start
        self.end = end
        self.crumbs = crumbs
        self.section_key = section_key
        self.may_refer = may_refer
        self.checksum = checksum

    def __getitem__(self, key):
        return getattr(self, key)

    def get(self, key, default=None):
        return getattr(self, key, default)


def graph_policy(db):
    """What the stored graph was built under: rebuild when the code policy or the snapshot folders change."""
    return GRAPH_POLICY_VERSION + ':' + json.dumps(list(snapshot_folders(db)))


def norm_text(text: str) -> str:
    if text.isascii():
        return text.lower()
    return ''.join(c for c in unicodedata.normalize('NFKD', text.casefold())
                   if not unicodedata.combining(c))


def extract_phrases(text: str) -> list[str]:
    """Estrae termini singoli specifici ed espressioni di 2-3 parole."""
    if 'http' in text:
        text = _URL_RE.sub(' ', text)
    text = _HEX_RE.sub(' ', text)
    out = []
    for line in norm_text(text).splitlines():
        for sent in _SENT_SPLIT_RE.split(line):
            tokens = _TOKEN_RE.findall(sent)
            n = len(tokens)
            for i, tok in enumerate(tokens):
                # Numeric identifiers or specific words
                is_code = tok.isdigit() and 3 <= len(tok) <= 6
                if not is_code and (tok in DOMAIN_GENERIC or len(tok) < 4 or tok.isdigit()):
                    continue
                out.append(tok)
                for length in (2, 3):
                    if i + length <= n:
                        piece = tokens[i:i + length]
                        last = piece[-1]
                        if last not in DOMAIN_GENERIC and len(last) >= 3 and not last.isdigit():
                            # Almeno una parola non generica oltre l'ultima o stopword interna
                            if not all(w in DOMAIN_GENERIC for w in piece):
                                out.append(' '.join(piece))
    return out


def split_sentences(text: str) -> list[str]:
    raw = re.split(r'(?<=[.!?])\s+|\n+', text)
    return [clean(s, 220) for s in raw if len(s.strip()) >= 18]


def classify_passage_cues(text: str, is_volatile_file: bool, *, include_phrases: bool = True) -> list[tuple[str, float, str, set[str] | None, dict]]:
    """Sentences carrying a relation cue, with the sentence span inside the passage."""
    results = []
    for start, end in sentence_spans(text):
        raw = text[start:end]
        sent = clean(raw, 220)
        is_vol_sent = bool(VOLATILE_SENT_RE.search(sent))
        found = analyze(raw)
        if not (is_vol_sent or found or is_volatile_file):
            continue
        sent_phrases = set(extract_phrases(sent))
        if not sent_phrases:
            continue
        kept_phrases = sent_phrases if include_phrases else None
        where = {'chars': (start, end)}
        matched = False
        if is_vol_sent:
            results.append(('appunto_volatile', 1.45, sent, kept_phrases, where | {'relation': 'volatile_note'}))
            matched = True
        if found:
            results.append((found['kind'], found['weight'], sent, kept_phrases,
                            where | {k: found[k] for k in ('relation', 'cue', 'condition', 'consequence', 'negated')}))
            matched = True
        if not matched and is_volatile_file:
            results.append(('appunto_volatile', 1.30, sent, kept_phrases, where | {'relation': 'volatile_note'}))
    return results


def _locate(passage_start, text, chars):
    """Byte range of a sentence in the normalized source text, and its hash."""
    a = passage_start + len(text[:chars[0]].encode('utf-8'))
    raw = text[chars[0]:chars[1]].encode('utf-8')
    return [a, a + len(raw)], hashlib.sha256(raw).hexdigest()


def _evidence(ref, meta_, resolver):
    """Where the cue sentence is, so a reader can check it against the source."""
    data = {'resolver': resolver, 'cue_in': ref, 'sentence_bytes': meta_['span'][0], 'sentence_sha256': meta_['span'][1]}
    data.update({k: v for k, v in meta_.items() if k not in ('chars', 'span')})
    return json.dumps(data, ensure_ascii=False, separators=(',', ':'))


def _title_key(title):
    return tuple(_TITLE_WORD_RE.findall(norm_text(title)))


def _bloom_hashes(phrase: str, bit_mask: int) -> tuple[int, int]:
    if _IS_64BIT:
        h = hash(phrase)
        return h & bit_mask, (h >> 26) & bit_mask
    raw = phrase.encode('utf-8')
    return zlib.crc32(raw) & bit_mask, zlib.adler32(raw) & bit_mask


def _flush_spill_chunk(spill, chunk: list[str]) -> None:
    if not chunk:
        return
    compressed = zlib.compress('\n'.join(chunk).encode('utf-8'), 1)
    spill.write(struct.pack('<I', len(compressed)))
    spill.write(compressed)
    chunk.clear()


def _iter_spill_chunks(spill):
    spill.seek(0)
    while True:
        hdr = spill.read(4)
        if not hdr:
            break
        (size,) = struct.unpack('<I', hdr)
        payload = zlib.decompress(spill.read(size)).decode('utf-8')
        for line in payload.split('\n'):
            idx_s, head_s, body_s = line.split('\t')
            yield int(idx_s), (head_s.split(_SPILL_SEP) if head_s else ()), (body_s.split(_SPILL_SEP) if body_s else ())


def explicit_references(passages, texts, resolver=None, body_start=None, *,
                        snapshots=None, live_resolver=None, ref_of=None):
    """Edges for references a document states itself: a link, a file name, a cited heading.

    A heading is resolved only when its title is unique in the corpus (or unique
    among live documents when snapshot copies exist) and is more than a generic
    word. A wikilink is resolved by `resolver` with the rule the census uses.
    `body_start` gives, for a source that opens with front matter, the byte
    where its text begins: a link to a document leads to its text, and a link
    listed in front matter ranks below one written in a sentence. Yields
    (src_idx, dst_idx, kind, anchor, cue, score, evidence).
    """
    body_start = body_start or {}
    snapshots = set(snapshots) if snapshots else set()
    first_of_section, first_of_source, by_path, by_name = {}, {}, {}, defaultdict(set)
    for idx, p in enumerate(passages):
        text_from = body_start.get(p['sid'], 0)
        current = first_of_source.get(p['sid'])
        # The first passage of a source; when it holds only front matter, the first one that reaches past it.
        if current is None or (current[1] and p['end'] > text_from):
            first_of_source[p['sid']] = (idx, p['end'] <= text_from)
        by_path[p['path']] = p['sid']
        by_name[posixpath.basename(p['path']).casefold()].add(p['sid'])
        if p['crumbs']:
            first_of_section.setdefault((p['sid'], tuple(p['crumbs'])), idx)
    first_of_source = {sid: idx for sid, (idx, _) in first_of_source.items()}
    titles = defaultdict(set)
    for (sid, crumbs), idx in first_of_section.items():
        key = _title_key(crumbs[-1])
        if len(key) > 8 or not key:
            continue
        specific = [w for w in key if w not in DOMAIN_GENERIC and len(w) >= 4]
        if len(specific) >= 2 or (len(key) == 1 and len(key[0]) >= 6 and specific):
            titles[key].add(idx)
    unique_titles = {}
    for key, v in titles.items():
        if len(v) == 1:
            unique_titles[key] = next(iter(v))
        elif snapshots:
            live_v = [idx for idx in v if passages[idx]['sid'] not in snapshots]
            if len(live_v) == 1:
                unique_titles[key] = live_v[0]

    def emit(src_idx, dst_idx, anchor, text, span, how, score=REFERENCE_SCORE):
        src, dst = passages[src_idx], passages[dst_idx]
        if src_idx == dst_idx or src['section_key'] == dst['section_key']:
            return
        raw = text[span[0]:span[1]]
        cue = clean(raw, 220)
        located = _locate(src['start'], text, span)
        src_ref = ref_of(src_idx) if ref_of is not None else src['ref']
        info = {'span': located, 'relation': 'reference', 'resolved_by': how}
        yield (src_idx, dst_idx, 'riferimento_esplicito', anchor, cue, score,
               _evidence(src_ref, info, 'explicit_reference'))
        found = analyze(raw)
        if found and not (src['sid'] in snapshots and dst['sid'] not in snapshots):
            # The citing sentence qualifies what it cites: a reader of the cited
            # rule should be sent to the passage that restricts or replaces it.
            # Never inject a reverse edge from a snapshot copy onto a live rule.
            info = {'span': located} | {k: found[k] for k in ('relation', 'cue', 'condition', 'consequence', 'negated')}
            yield (dst_idx, src_idx, found['kind'], anchor, cue, REFERENCE_SCORE - 5,
                   _evidence(src_ref, info, 'explicit_reference'))

    for src_idx, src in enumerate(passages):
        if not src['may_refer']:
            continue  # decided while the text was in memory; avoids a second read of the corpus
        text = texts(src_idx)
        spans = list(sentence_spans(text))
        if resolver is not None and '[[' in text and posixpath.splitext(src['path'])[1].lower() in FRONT_MATTER_FILES:
            for link in WIKILINK.finditer(text):
                if not QUOTES.isdisjoint(link.group(1)):
                    continue
                target_name = link.group(1).strip()
                state, sid = resolver.resolve('wikilink', target_name, src['path'])
                if state == 'ambiguous' and live_resolver is not None:
                    state, sid = live_resolver.resolve('wikilink', target_name, src['path'])
                if state != 'resolved' or sid == src['sid'] or sid not in first_of_source:
                    continue
                span = next(((a, b) for a, b in spans if a <= link.start() < b), (link.start(), link.end()))
                listed = src['start'] + len(text[:link.start()].encode('utf-8')) < body_start.get(src['sid'], 0)
                yield from emit(src_idx, first_of_source[sid], target_name, text, span,
                                'front matter link' if listed else 'wikilink', FRONT_MATTER_SCORE if listed else REFERENCE_SCORE)
        for link in MARKDOWN_LINK.finditer(text):
            target = unquote(link.group(2))
            if _SCHEME_RE.match(target):
                continue
            resolved = posixpath.normpath(posixpath.join(posixpath.dirname(src['path']), target))
            sid = by_path.get(resolved)
            if sid is not None and sid != src['sid']:
                span = next(((a, b) for a, b in spans if a <= link.start() < b), (link.start(), link.end()))
                yield from emit(src_idx, first_of_source[sid], resolved, text, span, 'markdown link')
        for start, end in spans:
            sentence = text[start:end]
            cue = REFERENCE_CUE.search(sentence)
            if not cue:
                continue
            tail = sentence[cue.end():]
            for name in _FILENAME_RE.findall(tail):
                sids = by_name.get(posixpath.basename(name).casefold(), ())
                if len(sids) > 1 and snapshots:
                    live_sids = sids - snapshots
                    if len(live_sids) == 1:
                        sids = live_sids
                if len(sids) == 1 and next(iter(sids)) != src['sid']:
                    yield from emit(src_idx, first_of_source[next(iter(sids))], name, text, (start, end), 'file name')
            words = _title_key(tail)[:24]
            position = 0
            while position < len(words):
                for length in range(min(8, len(words) - position), 0, -1):
                    target = unique_titles.get(words[position:position + length])
                    if target is not None:
                        yield from emit(src_idx, target, ' '.join(words[position:position + length]),
                                        text, (start, end), 'unique heading title')
                        position += length - 1
                        break
                position += 1


def build_dependencies(index_dir: Path, max_out_per_node: int = 5, verify: bool = False) -> dict:
    """Costruisce la tabella `dependencies` in `_atlas/atlas.sqlite` senza stampare testi."""
    started = time.perf_counter()
    with connect(index_dir, write=True) as db:
        ensure_schema(db)
        db.execute('BEGIN IMMEDIATE')
        db.execute('DELETE FROM dependencies')
        sources = {
            s['id']: (s['path'], s['cache'], s['sha'])
            for s in db.execute('SELECT id, path, cache, sha FROM sources ORDER BY id')
        }
        folders = snapshot_folders(db)
        snapshots = {sid for sid, (path, _, _) in sources.items() if in_snapshot_folder(path, folders)}
        sid_counts = db.execute("SELECT sid, COUNT(*) FROM nodes WHERE kind='passage' GROUP BY sid ORDER BY sid").fetchall()
        n_passages = sum(c for _, c in sid_counts)
        if not n_passages:
            sync_memory(db, index_dir)
            set_meta(db, 'graph_edition', meta(db, 'edition'))
            set_meta(db, 'graph_policy_version', graph_policy(db))
            events.append(db, 'graph_built', {'edition': meta(db, 'edition'), 'edges': 0})
            db.commit()
            return {'passages': 0, 'edges': 0}

        n_live = sum(c for sid, c in sid_counts if sid not in snapshots)
        use_spill = n_live > _SPILL_THRESHOLD

        passages: list[_Passage] = []
        cues_by_idx: list[list[tuple[str, float, str, dict]] | None] = []
        may_refer_texts: dict[int, str] = {}
        may_refer_bytes = 0

        phrase_to_id: dict[str, int] = {}
        id_to_phrase: list[str] = []
        df = array('I')
        head_df = array('I')
        in_cue = bytearray()
        raw_head: list[tuple[int, ...]] = []
        raw_all: list[tuple[int, ...]] = []

        if use_spill:
            # 32M bits (4 MiB) per filter keeps total Bloom overhead at 12 MiB; intersecting
            # bloom_dup and bloom_cue keeps exact df/head_df for every cue-reachable phrase
            # while dropping both df==1 hapax phrases and filler phrases unreachable from cues.
            n_bits = 1 << 25
            bit_mask = n_bits - 1
            bloom_once = bytearray(n_bits >> 3)
            bloom_dup = bytearray(n_bits >> 3)
            bloom_cue = bytearray(n_bits >> 3)
            spill = tempfile.TemporaryFile()
            spill_chunk: list[str] = []
        else:
            bloom_once = bloom_dup = bloom_cue = spill = spill_chunk = None
            bit_mask = 0

        try:
            for sid, _ in sid_counts:
                src_path, src_cache, _ = sources[sid]
                check_source(db, index_dir, sid, verify=verify)
                if not src_cache:
                    raise AtlasError('Indice aggiornato durante la lettura (index updated while reading): ripetere il comando.')
                cache = safe_child(index_dir, src_cache)
                if not cache.is_file():
                    raise AtlasError('Indice aggiornato durante la lettura (index updated while reading): ripetere il comando.')
                is_snapshot = sid in snapshots
                is_vol = False if is_snapshot else bool(VOLATILE_PATH_RE.search(src_path))
                sid_rows = db.execute(
                    "SELECT id, label, crumbs, start, end, checksum FROM nodes WHERE sid=? AND kind='passage' ORDER BY start, id",
                    (sid,),
                ).fetchall()
                prev_crumbs_raw = None
                prev_crumbs: tuple[str, ...] = ()
                prev_sec_key = None
                with cache.open('rb') as stream:
                    for r in sid_rows:
                        r_start, r_end = r['start'], r['end']
                        stream.seek(r_start)
                        raw = stream.read(r_end - r_start)
                        if len(raw) != r_end - r_start or digest(raw) != r['checksum']:
                            raise AtlasError('Testo derivato alterato o troncato; eseguire prepara --ricostruisci.')
                        text = raw.decode('utf-8', errors='replace')
                        crumbs_raw = r['crumbs']
                        if crumbs_raw == prev_crumbs_raw and prev_crumbs:
                            crumbs = prev_crumbs
                            sec_key = prev_sec_key
                        else:
                            crumbs = tuple(json.loads(crumbs_raw))
                            sec_key = (sid, crumbs[:2] if crumbs else (r['label'],))
                            prev_crumbs_raw = crumbs_raw
                            prev_crumbs = crumbs
                            prev_sec_key = sec_key
                        may_refer = bool('[[' in text or REFERENCE_CUE.search(text) or MARKDOWN_LINK.search(text))
                        idx = len(passages)
                        passages.append(_Passage(
                            r['id'], sid, src_path, r_start, r_end, crumbs, sec_key, may_refer, r['checksum'],
                        ))
                        if may_refer and may_refer_bytes < _MAY_REFER_CACHE_LIMIT:
                            may_refer_texts[idx] = text
                            may_refer_bytes += len(text)

                        if is_snapshot:
                            cues_by_idx.append(None)
                            if not use_spill:
                                raw_head.append(())
                                raw_all.append(())
                            continue

                        heading_text = ' '.join(crumbs[-2:]) if crumbs else r['label']
                        raw_cues = classify_passage_cues(text, is_vol, include_phrases=False)
                        has_cues = bool(raw_cues)
                        if raw_cues:
                            compact_cues = []
                            for kind, weight, sent, _, cue_meta in raw_cues:
                                cue_meta['span'] = _locate(r_start, text, cue_meta.pop('chars'))
                                compact_cues.append((kind, weight, sent, cue_meta))
                            cues_by_idx.append(compact_cues)
                        else:
                            cues_by_idx.append(None)

                        if use_spill:
                            head_set = set(extract_phrases(heading_text))
                            body_only = set(extract_phrases(text)) - head_set
                            for ph in head_set:
                                h1, h2 = _bloom_hashes(ph, bit_mask)
                                b1, m1 = h1 >> 3, 1 << (h1 & 7)
                                b2, m2 = h2 >> 3, 1 << (h2 & 7)
                                if (bloom_once[b1] & m1) and (bloom_once[b2] & m2):
                                    bloom_dup[b1] |= m1
                                    bloom_dup[b2] |= m2
                                else:
                                    bloom_once[b1] |= m1
                                    bloom_once[b2] |= m2
                                if has_cues:
                                    bloom_cue[b1] |= m1
                                    bloom_cue[b2] |= m2
                            for ph in body_only:
                                h1, h2 = _bloom_hashes(ph, bit_mask)
                                b1, m1 = h1 >> 3, 1 << (h1 & 7)
                                b2, m2 = h2 >> 3, 1 << (h2 & 7)
                                if (bloom_once[b1] & m1) and (bloom_once[b2] & m2):
                                    bloom_dup[b1] |= m1
                                    bloom_dup[b2] |= m2
                                else:
                                    bloom_once[b1] |= m1
                                    bloom_once[b2] |= m2
                                if has_cues:
                                    bloom_cue[b1] |= m1
                                    bloom_cue[b2] |= m2
                            if has_cues:
                                for _, _, sent, _ in cues_by_idx[idx]:
                                    for ph in extract_phrases(sent):
                                        h1, h2 = _bloom_hashes(ph, bit_mask)
                                        bloom_cue[h1 >> 3] |= 1 << (h1 & 7)
                                        bloom_cue[h2 >> 3] |= 1 << (h2 & 7)
                            spill_chunk.append(f'{idx}\t{_SPILL_SEP.join(head_set)}\t{_SPILL_SEP.join(body_only)}')
                            if len(spill_chunk) >= _SPILL_CHUNK_PASSAGES:
                                _flush_spill_chunk(spill, spill_chunk)
                        else:
                            seen_p = set()
                            hp_ids = []
                            for ph in extract_phrases(heading_text):
                                pid = phrase_to_id.get(ph)
                                if pid is None:
                                    pid = len(id_to_phrase)
                                    phrase_to_id[ph] = pid
                                    id_to_phrase.append(ph)
                                    df.append(0)
                                    head_df.append(0)
                                    in_cue.append(0)
                                if pid not in seen_p:
                                    seen_p.add(pid)
                                    hp_ids.append(pid)
                                    df[pid] += 1
                                    head_df[pid] += 1
                                    if has_cues:
                                        in_cue[pid] = 1
                            ap_ids = list(hp_ids)
                            for ph in extract_phrases(text):
                                pid = phrase_to_id.get(ph)
                                if pid is None:
                                    pid = len(id_to_phrase)
                                    phrase_to_id[ph] = pid
                                    id_to_phrase.append(ph)
                                    df.append(0)
                                    head_df.append(0)
                                    in_cue.append(0)
                                if pid not in seen_p:
                                    seen_p.add(pid)
                                    ap_ids.append(pid)
                                    df[pid] += 1
                                    if has_cues:
                                        in_cue[pid] = 1
                            if has_cues:
                                for _, _, sent, _ in cues_by_idx[idx]:
                                    for ph in extract_phrases(sent):
                                        pid = phrase_to_id.get(ph)
                                        if pid is not None:
                                            in_cue[pid] = 1
                            raw_head.append(tuple(hp_ids))
                            raw_all.append(tuple(ap_ids))

            if use_spill:
                _flush_spill_chunk(spill, spill_chunk)
                bloom_once = None
                raw_head = [()] * n_passages
                raw_all = [()] * n_passages
                for idx, head_phrases, body_only in _iter_spill_chunks(spill):
                    has_cues = cues_by_idx[idx] is not None
                    hp_ids = []
                    for ph in head_phrases:
                        h1, h2 = _bloom_hashes(ph, bit_mask)
                        b1, m1 = h1 >> 3, 1 << (h1 & 7)
                        b2, m2 = h2 >> 3, 1 << (h2 & 7)
                        if not ((bloom_dup[b1] & m1) and (bloom_dup[b2] & m2)
                                and (bloom_cue[b1] & m1) and (bloom_cue[b2] & m2)):
                            continue
                        pid = phrase_to_id.get(ph)
                        if pid is None:
                            pid = len(id_to_phrase)
                            phrase_to_id[ph] = pid
                            id_to_phrase.append(ph)
                            df.append(0)
                            head_df.append(0)
                            in_cue.append(0)
                        hp_ids.append(pid)
                        df[pid] += 1
                        head_df[pid] += 1
                        if has_cues:
                            in_cue[pid] = 1
                    ap_ids = list(hp_ids)
                    for ph in body_only:
                        h1, h2 = _bloom_hashes(ph, bit_mask)
                        b1, m1 = h1 >> 3, 1 << (h1 & 7)
                        b2, m2 = h2 >> 3, 1 << (h2 & 7)
                        if not ((bloom_dup[b1] & m1) and (bloom_dup[b2] & m2)
                                and (bloom_cue[b1] & m1) and (bloom_cue[b2] & m2)):
                            continue
                        pid = phrase_to_id.get(ph)
                        if pid is None:
                            pid = len(id_to_phrase)
                            phrase_to_id[ph] = pid
                            id_to_phrase.append(ph)
                            df.append(0)
                            head_df.append(0)
                            in_cue.append(0)
                        ap_ids.append(pid)
                        df[pid] += 1
                        if has_cues:
                            in_cue[pid] = 1
                    if has_cues:
                        for _, _, sent, _ in cues_by_idx[idx]:
                            for ph in extract_phrases(sent):
                                pid = phrase_to_id.get(ph)
                                if pid is not None:
                                    in_cue[pid] = 1
                    if hp_ids:
                        raw_head[idx] = tuple(hp_ids)
                    if ap_ids:
                        raw_all[idx] = tuple(ap_ids)
                bloom_dup = bloom_cue = None
        finally:
            if spill is not None:
                spill.close()

        # Release the full phrase_to_id lookup immediately before anchor compaction to avoid peak overlap.
        phrase_to_id.clear()
        del phrase_to_id

        candidate_edges = defaultdict(list)  # src_idx -> list of (score, dst_idx, kind, anchor, cue, evidence, origin)
        valid_anchors_count = 0

        if n_live:
            max_df_multi = max(10, min(85, int(n_live * 0.032)))
            max_df_single = max(8, min(40, int(n_live * 0.015)))

            # Only phrases that appear in at least one cue-bearing passage can ever participate in
            # heuristic edge matching; filtering them keeps peak RAM flat without altering any edge.
            valid_items = []
            n_unique = len(df)
            for old_pid in range(n_unique):
                count = df[old_pid]
                if count < 2 or not in_cue[old_pid]:
                    continue
                ph = id_to_phrase[old_pid]
                words_count = ph.count(' ') + 1
                if words_count >= 2 and count <= max_df_multi:
                    idf = math.log(1.0 + n_live / count)
                    valid_items.append((ph, old_pid, idf * (1.35 if words_count == 2 else 1.65), count, 1))
                elif words_count == 1 and head_df[old_pid] >= 1 and count <= max_df_single:
                    idf = math.log(1.0 + n_live / count)
                    valid_items.append((ph, old_pid, idf * 1.15, count, 0))

            # Assign compact 0..K-1 anchor IDs in lexicographical phrase order so integer
            # ordering preserves exact v3 string tie-breaking without string comparisons.
            valid_items.sort(key=lambda item: item[0])
            del id_to_phrase, df, head_df, in_cue

            old_to_compact = array('i', [-1]) * n_unique
            id_to_phrase_valid: list[str] = []
            anchor_weight: list[float] = []
            anchor_df = array('I')
            anchor_is_multi = bytearray()
            for new_pid, (ph, old_pid, weight, count, is_multi) in enumerate(valid_items):
                old_to_compact[old_pid] = new_pid
                id_to_phrase_valid.append(ph)
                anchor_weight.append(weight)
                anchor_df.append(count)
                anchor_is_multi.append(is_multi)
            valid_anchors_count = len(anchor_weight)
            del valid_items

            # Indice inverso: ancora -> passaggi che la definiscono nel titolo (sezioni canoniche)
            canonical_by_anchor: dict[int, list[int]] = defaultdict(list)
            for idx in range(n_passages):
                rh = raw_head[idx]
                if rh:
                    vh = tuple(new_p for p in rh if (new_p := old_to_compact[p]) >= 0)
                    raw_head[idx] = vh
                    for pid in vh:
                        canonical_by_anchor[pid].append(idx)
                ra = raw_all[idx]
                if ra:
                    raw_all[idx] = tuple(new_p for p in ra if (new_p := old_to_compact[p]) >= 0)
            valid_head = raw_head
            valid_all = raw_all
            del old_to_compact

            valid_phrase_to_id = {ph: pid for pid, ph in enumerate(id_to_phrase_valid)}

            for dst_idx, dst_cues in enumerate(cues_by_idx):
                if not dst_cues or not valid_all[dst_idx]:
                    continue
                dst = passages[dst_idx]
                dst_all_set = set(valid_all[dst_idx])
                dst_head = valid_head[dst_idx]
                dst_head_set = set(dst_head)
                # Per ogni frase condizionale/eccezione/appunto in dst, cerchiamo le sezioni principali src
                for kind, kind_mult, cue_sent, cue_meta in dst_cues:
                    sent_anchors = {
                        pid for ph in extract_phrases(cue_sent)
                        if (pid := valid_phrase_to_id.get(ph)) is not None
                    }
                    active_anchors = sent_anchors or dst_head
                    if not active_anchors:
                        continue

                    # Trova candidati src che hanno queste ancore nel titolo della sezione
                    src_matches = defaultdict(set)
                    for pid in active_anchors:
                        for src_idx in canonical_by_anchor.get(pid, ()):
                            if src_idx != dst_idx:
                                src_matches[src_idx].add(pid)

                    for src_idx, shared in src_matches.items():
                        src = passages[src_idx]
                        # Evita passaggi adiacenti nella stessa sezione dello stesso file (già coperti da --vicini 1)
                        if src.sid == dst.sid and abs(src.id - dst.id) <= 2:
                            continue
                        if src.section_key == dst.section_key:
                            continue

                        # Richiedi che l'ancora condivisa sia nel titolo di src e sia specifica:
                        # o multi-parola, o termine raro nel titolo (df <= 18), oppure accompagnata da una seconda ancora
                        src_head = valid_head[src_idx]
                        all_shared = shared | dst_all_set.intersection(valid_all[src_idx])
                        has_strong_head = any(
                            pid in src_head and (anchor_is_multi[pid] or anchor_df[pid] <= 18 or len(all_shared) >= 2)
                            for pid in shared
                        )
                        if not has_strong_head:
                            continue

                        best_pid = max(sorted(shared), key=lambda pid: anchor_weight[pid] * (1.35 if pid in sent_anchors else 1.0))
                        # Non sommare varianti sovrapposte della stessa frase
                        distinct_shared = []
                        distinct_strs = []
                        for pid in sorted(all_shared, key=lambda x: (-anchor_weight[x], x)):
                            ph = id_to_phrase_valid[pid]
                            if not any(ph in old or old in ph for old in distinct_strs):
                                distinct_shared.append(pid)
                                distinct_strs.append(ph)
                                if len(distinct_shared) == 2:
                                    break
                        base_score = sum(anchor_weight[pid] for pid in distinct_shared)
                        cross_file_bonus = 1.45 if src.sid != dst.sid else 1.0
                        in_sent_bonus = 1.30 if best_pid in sent_anchors else 1.0
                        head_to_head_bonus = 1.25 if not dst_head_set.isdisjoint(src_head) else 1.0
                        score = round(base_score * kind_mult * cross_file_bonus * in_sent_bonus * head_to_head_bonus, 3)

                        if score >= 7.5:
                            candidate_edges[src_idx].append(
                                (score, dst_idx, kind, id_to_phrase_valid[best_pid], cue_sent, (dst_idx, cue_meta), 'heuristic')
                            )

            del valid_head, valid_all, canonical_by_anchor, anchor_weight, anchor_df, anchor_is_multi, id_to_phrase_valid, valid_phrase_to_id
        else:
            del id_to_phrase, df, head_df, in_cue, raw_head, raw_all
        del cues_by_idx

        identity = meta(db, 'identity', '')
        ref_cache: dict[int, str] = {}

        def ref_of(idx: int) -> str:
            ref = ref_cache.get(idx)
            if ref is None:
                p = passages[idx]
                raw = 'n' + str(p.id)
                binding = json_text(('passage', p.start, p.end, p.checksum, sources[p.sid][2], p.path))
                ref = raw + '-' + digest((identity + raw + binding).encode())[:8]
                ref_cache[idx] = ref
            return ref

        open_cache = [None, None]  # [sid, stream]

        def passage_text(idx: int) -> str:
            cached = may_refer_texts.pop(idx, None)
            if cached is not None:
                return cached
            p = passages[idx]
            if open_cache[0] != p.sid:
                if open_cache[1] is not None:
                    open_cache[1].close()
                cache = safe_child(index_dir, sources[p.sid][1])
                if not cache.is_file():
                    raise AtlasError('Indice aggiornato durante la lettura (index updated while reading): ripetere il comando.')
                open_cache[0] = p.sid
                open_cache[1] = cache.open('rb')
            stream = open_cache[1]
            stream.seek(p.start)
            raw = stream.read(p.end - p.start)
            if len(raw) != p.end - p.start or digest(raw) != p.checksum:
                raise AtlasError('Testo derivato alterato o troncato; eseguire prepara --ricostruisci.')
            return raw.decode('utf-8', errors='replace')

        raw_aliases = json.loads(meta(db, 'twin_aliases', '{}'))
        sid_by_path = {path: sid for sid, (path, _, _) in sources.items()}
        twin_aliases = {sid_by_path[p]: sid_by_path[t] for p, t in raw_aliases.items() if p in sid_by_path and t in sid_by_path}
        resolver = Resolver(((sid, path) for sid, (path, _, _) in sources.items()), aliases=twin_aliases)
        live_aliases = {k: v for k, v in twin_aliases.items() if k not in snapshots and v not in snapshots}
        live_resolver = (
            Resolver(((sid, path) for sid, (path, _, _) in sources.items() if sid not in snapshots), aliases=live_aliases)
            if snapshots else None
        )
        body_start = {r['sid']: r['start'] for r in db.execute("SELECT sid,start FROM census WHERE facet='body'")}
        try:
            for src_idx, dst_idx, kind, anchor, cue, score, evidence in explicit_references(
                passages, passage_text, resolver, body_start,
                snapshots=snapshots, live_resolver=live_resolver, ref_of=ref_of,
            ):
                candidate_edges[src_idx].append((score, dst_idx, kind, anchor, cue, evidence, 'reference'))
        finally:
            if open_cache[1] is not None:
                open_cache[1].close()
            may_refer_texts.clear()

        # Selezione diversificata per ogni nodo sorgente (insert a batch per contenere la RAM)
        batch = []
        by_kind = Counter()
        edges_total = 0
        cross_file_count = 0
        explicit_ref_count = 0
        nodes_with_out = set()
        nodes_with_in = set()
        insert_sql = 'INSERT OR REPLACE INTO dependencies(src, dst, kind, anchor, cue, score, relation, origin, evidence) VALUES(?,?,?,?,?,?,?,?,?)'

        for src_idx, items in candidate_edges.items():
            items.sort(key=lambda x: (-x[0], x[1]))
            picked = 0
            seen_dst = set()
            seen_sec = Counter()
            src_p = passages[src_idx]
            for score, dst_idx, kind, anchor, cue, evidence, origin in items:
                if dst_idx in seen_dst:
                    continue
                dst_p = passages[dst_idx]
                sec = dst_p.section_key
                if seen_sec[sec] >= 2:
                    continue
                seen_dst.add(dst_idx)
                seen_sec[sec] += 1
                if not isinstance(evidence, str):
                    holder, cue_meta = evidence
                    relation = cue_meta.get('relation', '')
                    evidence = _evidence(ref_of(holder), cue_meta, 'lexical_anchor')
                else:
                    relation = json.loads(evidence).get('relation', '')
                batch.append((src_p.id, dst_p.id, kind, anchor, cue, score, relation, origin, evidence))
                by_kind[kind] += 1
                edges_total += 1
                if origin == 'reference':
                    explicit_ref_count += 1
                if src_p.sid != dst_p.sid:
                    cross_file_count += 1
                nodes_with_out.add(src_p.id)
                nodes_with_in.add(dst_p.id)
                picked += 1
                if len(batch) >= _INSERT_BATCH:
                    db.executemany(insert_sql, batch)
                    batch.clear()
                if picked >= max_out_per_node:
                    break
        if batch:
            db.executemany(insert_sql, batch)
            batch.clear()
        candidate_edges.clear()
        ref_cache.clear()
        passages.clear()

        sync_memory(db, index_dir)
        set_meta(db, 'graph_edition', meta(db, 'edition'))
        set_meta(db, 'graph_policy_version', graph_policy(db))
        events.append(db, 'graph_built', {'edition': meta(db, 'edition'), 'edges': edges_total})
        db.commit()

    elapsed = round(time.perf_counter() - started, 3)
    return {
        'passages': n_passages,
        'valid_anchors': valid_anchors_count,
        'edges_total': edges_total,
        'edges_cross_file': cross_file_count,
        'edges_by_kind': dict(by_kind),
        'edges_from_explicit_references': explicit_ref_count,
        'nodes_with_outgoing_deps': len(nodes_with_out),
        'nodes_with_incoming_deps': len(nodes_with_in),
        'nodes_involved': len(nodes_with_out | nodes_with_in),
        'seconds': elapsed,
    }
