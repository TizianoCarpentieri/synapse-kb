"""Document hygiene: heuristic plain-text sectioning, cross-format twins and inline notices.

All detections here are conservative and non-executing:
- Heuristic `.txt` headings carry `origin = 'euristica'` and sit above bounded passages.
- Cross-format twins are verified by stratified start/middle/end word overlap and word-count delta.
- Inline notices (`candidate_notice`) are reported for owner review and NEVER executed as instructions.
"""
from __future__ import annotations

from collections import defaultdict
from pathlib import Path
import posixpath
import re

from .common import clean, words

TEXT_TWIN_EXTS = frozenset({'.txt', '.md', '.markdown', '.mdx'})
MAX_HEURISTIC_BYTES = 16 * 1024 * 1024
MIN_HEURISTIC_WORDS = 800

_MD_HEADING_RE = re.compile(r'^ {0,3}#{1,6}[ \t]+\S')
_BULLET_START_RE = re.compile(r'^(?:[-*•–—>|]|\d+\)\s|https?://|www\.)', re.I)
_TERMINAL_SENT_RE = re.compile(r'[.;,!]$')
_PURE_NUM_DATE_RE = re.compile(r'^[\d\s./:,€$%+-]+$')
_TOP_HEADING_RE = re.compile(r'^(?:(?:CAPITOLO|SEZIONE|PARTE|ARTICOLO|CHAPTER|SECTION|PART)\b|\d+\.\s+[A-ZÀ-ÖØ-Þ])')
_SUB_HEADING_RE = re.compile(r'^\d+\.\d+(?:\.\d+)?\.?\s+\S')

_NOTICE_BRACKET_RE = re.compile(
    r'^\s*\[[^\]]{3,220}(?:istruzion\w*|non divulgare|disclaimer|nota per|da tenere a mente|'
    r'internal only|do not share|do not disclose|confidential|riservat\w*|uso interno|'
    r'notebook\s*lm|system prompt)[^\]]*\]',
    re.I,
)
_NOTICE_TEXT_RE = re.compile(
    r'\b(?:non (?:sono )?fornit[aei] da|disclaimer|uso interno|non divulgare|'
    r'riservat[oaie] agl?i? operator\w*|internal use only|do not disclose|'
    r'do not share externally|for internal reference|not official advice|'
    r'non costituisc\w+ consulenza|informazioni a scopo (?:puramente )?informativo|'
    r'tratt[aeio] da guide sulle agevolazioni)\b',
    re.I,
)


def heuristic_txt_headings(path: Path, enc: str) -> dict[int, tuple[int, str, str]]:
    """Conservatively detect section headings in unstructured `.txt` files.

    Returns `{line_no_1based: (level, title, 'euristica')}` only when the file
    has >= 800 words, zero Markdown headings, and >= 2 coherent sections with
    substantive body text between headings.
    """
    try:
        if path.stat().st_size > MAX_HEURISTIC_BYTES:
            return {}
        raw = path.read_text(encoding=enc, errors='strict')
    except (OSError, UnicodeDecodeError):
        return {}
    if len(raw.split()) < MIN_HEURISTIC_WORDS:
        return {}
    lines = raw.splitlines()
    if any(_MD_HEADING_RE.match(ln) for ln in lines):
        return {}

    raw_candidates = []
    n = len(lines)
    for idx, line in enumerate(lines):
        s = line.strip()
        if not (4 <= len(s) <= 110):
            continue
        prev_blank = (idx == 0) or (not lines[idx - 1].strip())
        if not prev_blank:
            continue
        if _BULLET_START_RE.match(s) or _TERMINAL_SENT_RE.search(s) or _PURE_NUM_DATE_RE.match(s):
            continue
        toks = s.split()
        if not (1 <= len(toks) <= 14):
            continue
        if s.endswith('?') and len(toks) > 12:
            continue
        if s == s.lower():
            continue
        first_alpha = next((ch for ch in s if ch.isalpha()), '')
        if not first_alpha or not first_alpha.isupper():
            continue
        # Must be followed by body text (either immediately or after a blank line)
        next_nonblank = None
        for j in range(idx + 1, min(n, idx + 4)):
            if lines[j].strip():
                next_nonblank = j
                break
        if next_nonblank is None:
            continue
        raw_candidates.append(idx)

    if len(raw_candidates) < 2:
        return {}

    # Require substantive body (>= 25 words) after each kept heading before the next heading
    # to prevent turning short lists, tables or one-word-per-line dumps into fake headings.
    kept = []
    for pos, idx in enumerate(raw_candidates):
        end_idx = raw_candidates[pos + 1] if pos + 1 < len(raw_candidates) else n
        body_lines = [lines[j].strip() for j in range(idx + 1, end_idx) if lines[j].strip()]
        body_words = sum(len(bl.split()) for bl in body_lines)
        if body_words >= 25 and (len(body_lines) >= 2 or body_words >= 40):
            kept.append(idx)

    if len(kept) < 2:
        return {}

    # Guard against noisy false positives (too many tiny sections relative to file size)
    total_words = len(raw.split())
    if total_words / len(kept) < 40:
        return {}

    def is_major(s: str) -> bool:
        letters = [c for c in s if c.isalpha()]
        all_caps = bool(letters) and sum(c.isupper() for c in letters) / len(letters) >= 0.85 and len(letters) >= 4
        return all_caps or bool(_TOP_HEADING_RE.match(s))

    has_major = any(is_major(lines[i].strip()) for i in kept)
    has_minor = any((not is_major(lines[i].strip())) or bool(_SUB_HEADING_RE.match(lines[i].strip())) for i in kept)

    result = {}
    for idx in kept:
        title = clean(lines[idx].strip(), 400)
        if _SUB_HEADING_RE.match(title):
            level = 2
        elif has_major and has_minor:
            level = 1 if is_major(title) else 2
        else:
            level = 1
        result[idx + 1] = (level, title, 'euristica')
    return result


def detect_candidate_notices(source_path: str, cache_path: Path) -> list[dict]:
    """Detect inline disclaimers/directives near the start or end of a normalized text.

    Strictly non-executing metadata (Contract Rules 7 & 9).
    """
    if not cache_path or not cache_path.is_file():
        return []
    size = cache_path.stat().st_size
    if size == 0:
        return []
    found = []
    seen_excerpts = set()

    with cache_path.open('rb') as f:
        head = f.read(16384).decode('utf-8', errors='replace')
        head_lines = head.splitlines()
        non_empty_seen = 0
        for line_no, line in enumerate(head_lines, 1):
            s = line.strip()
            if not s:
                continue
            non_empty_seen += 1
            if non_empty_seen > 15:
                break
            if _NOTICE_BRACKET_RE.search(s) or _NOTICE_TEXT_RE.search(s):
                ex = clean(s, 220)
                if ex not in seen_excerpts:
                    seen_excerpts.add(ex)
                    found.append({'path': source_path, 'position': 'opening', 'line': line_no, 'excerpt': ex})

        if size > 16384:
            f.seek(max(0, size - 12288))
            tail = f.read().decode('utf-8', errors='replace')
            tail_lines = tail.splitlines()[1:]  # skip partial first line
            non_empty_tail = [ln.strip() for ln in tail_lines if ln.strip()][-10:]
            for s in non_empty_tail:
                if _NOTICE_BRACKET_RE.search(s) or _NOTICE_TEXT_RE.search(s):
                    ex = clean(s, 220)
                    if ex not in seen_excerpts:
                        seen_excerpts.add(ex)
                        found.append({'path': source_path, 'position': 'closing', 'line': None, 'excerpt': ex})
    return found[:6]


def _stratified_slices(tokens: list[str]) -> tuple[set[str], set[str], set[str]]:
    n = len(tokens)
    width = max(40, min(400, int(n * 0.15)))
    start = set(tokens[:width])
    mid_start = max(0, (n - width) // 2)
    middle = set(tokens[mid_start:mid_start + width])
    end = set(tokens[max(0, n - width):])
    return start, middle, end


def _jaccard(a: set[str], b: set[str]) -> float:
    if not a and not b:
        return 1.0
    union = len(a | b)
    return len(a & b) / union if union else 0.0


def compare_word_lists(pdf_tokens: list[str], txt_tokens: list[str]) -> dict:
    """Compare two normalized word streams across stratified start/mid/end spans + word delta."""
    n_pdf, n_txt = len(pdf_tokens), len(txt_tokens)
    if n_pdf < 20 or n_txt < 20:
        return {'is_twin': False, 'word_delta': 1.0, 'overlap': [0.0, 0.0, 0.0],
                'words_pdf': n_pdf, 'words_text': n_txt}
    delta = abs(n_pdf - n_txt) / max(n_pdf, n_txt)
    p_slices = _stratified_slices(pdf_tokens)
    t_slices = _stratified_slices(txt_tokens)
    overlaps = [_jaccard(a, b) for a, b in zip(p_slices, t_slices)]
    avg_ov = sum(overlaps) / 3.0
    is_twin = (delta <= 0.05) and (min(overlaps) >= 0.60) and (avg_ov >= 0.75)
    return {
        'is_twin': is_twin,
        'word_delta': round(delta, 4),
        'overlap': [round(v, 3) for v in overlaps],
        'words_pdf': n_pdf,
        'words_text': n_txt,
    }


def _strip_pdf_page_markers(text: str) -> str:
    return re.sub(r'(?m)^# Pagina \d+\s*$', '', text)


def check_pdf_twin_before_extract(pdf_path: Path, txt_path: Path) -> dict:
    """Verify if `pdf_path` is a cross-format twin of `txt_path` before full indexing.

    Skips only when stratified overlap + <=5% word-count delta pass AND the PDF
    is not newer than the text twin.
    """
    try:
        pdf_stat = pdf_path.stat()
        txt_stat = txt_path.stat()
    except OSError:
        return {'is_twin': False, 'reason': 'stat_failed'}
    if pdf_stat.st_mtime_ns > txt_stat.st_mtime_ns:
        return {'is_twin': False, 'pdf_newer': True, 'reason': 'pdf_newer_than_text'}
    try:
        from pypdf import PdfReader
    except ImportError:
        return {'is_twin': False, 'reason': 'pypdf_unavailable'}
    try:
        from .extract import encoding
        txt_enc = encoding(txt_path)
        txt_tokens = words(txt_path.read_text(encoding=txt_enc, errors='replace'))
        if len(txt_tokens) < 20:
            return {'is_twin': False, 'reason': 'text_too_short'}
        reader = PdfReader(str(pdf_path))
        if reader.is_encrypted and not reader.decrypt(''):
            return {'is_twin': False, 'reason': 'pdf_encrypted'}
        pages = reader.pages
        n_pages = len(pages)
        if n_pages == 0:
            return {'is_twin': False, 'reason': 'pdf_empty'}
        # Quick stratified pre-check on first/mid/last pages before reading every page
        if n_pages > 6:
            txt_set = set(txt_tokens)
            probe_idxs = [0, n_pages // 2, n_pages - 1]
            probe_tokens = []
            for pi in probe_idxs:
                probe_tokens.extend(words(pages[pi].extract_text() or ''))
            if not probe_tokens:
                return {'is_twin': False, 'reason': 'pdf_no_text'}
            containment = sum(1 for t in probe_tokens if t in txt_set) / len(probe_tokens)
            if containment < 0.70:
                return {'is_twin': False, 'reason': 'stratified_probe_mismatch'}
        pdf_tokens = []
        for page in pages:
            pdf_tokens.extend(words(page.extract_text() or ''))
        res = compare_word_lists(pdf_tokens, txt_tokens)
        res['pdf_newer'] = False
        return res
    except Exception:
        return {'is_twin': False, 'reason': 'extract_error'}


def find_stem_twins(files: list[tuple[Path, str]]) -> dict[str, tuple[Path, str]]:
    """Map PDF relative paths to their same-folder same-stem text sibling `(path, rel)`."""
    by_key = defaultdict(list)
    for path, rel in files:
        parent = posixpath.dirname(rel)
        stem = posixpath.splitext(posixpath.basename(rel))[0].casefold()
        by_key[(parent, stem)].append((path, rel, path.suffix.lower()))
    pairs = {}
    for items in by_key.values():
        pdfs = [(p, r) for p, r, ext in items if ext == '.pdf']
        txts = [(p, r, ext) for p, r, ext in items if ext in TEXT_TWIN_EXTS]
        if len(pdfs) == 1 and txts:
            # Prefer .md over .txt if both exist
            txts.sort(key=lambda x: (0 if x[2] in ('.md', '.markdown', '.mdx') else 1, x[1]))
            pairs[pdfs[0][1]] = (txts[0][0], txts[0][1])
    return pairs


def detect_cache_twins(db, index: Path, skipped_map: dict[str, dict] | None = None) -> list[dict]:
    """Report all verified cross-format twins (both skipped and co-indexed)."""
    skipped_map = skipped_map or {}
    sources = [dict(r) for r in db.execute('SELECT id,path,status,cache,mtime FROM sources ORDER BY path')]
    by_path = {s['path']: s for s in sources}
    by_key = defaultdict(list)
    for s in sources:
        parent = posixpath.dirname(s['path'])
        stem = posixpath.splitext(posixpath.basename(s['path']))[0].casefold()
        ext = posixpath.splitext(s['path'])[1].lower()
        by_key[(parent, stem)].append((s, ext))

    twins = []
    for items in by_key.values():
        pdfs = [s for s, ext in items if ext == '.pdf']
        txts = [s for s, ext in items if ext in TEXT_TWIN_EXTS and s['status'] == 'ok']
        if len(pdfs) != 1 or not txts:
            continue
        pdf_src = pdfs[0]
        txts.sort(key=lambda s: (0 if posixpath.splitext(s['path'])[1].lower() in ('.md', '.markdown', '.mdx') else 1, s['path']))
        txt_src = txts[0]
        if pdf_src['status'] == 'skipped_twin':
            info = skipped_map.get(pdf_src['path'], {})
            twins.append({
                'pdf': pdf_src['path'],
                'text': txt_src['path'],
                'skipped': True,
                'word_delta': info.get('word_delta'),
                'overlap': info.get('overlap'),
                'pdf_newer': False,
            })
        elif pdf_src['status'] == 'ok' and pdf_src['cache'] and txt_src['cache']:
            p_cache = index / pdf_src['cache']
            t_cache = index / txt_src['cache']
            if p_cache.is_file() and t_cache.is_file():
                p_toks = words(_strip_pdf_page_markers(p_cache.read_text(encoding='utf-8', errors='replace')))
                t_toks = words(t_cache.read_text(encoding='utf-8', errors='replace'))
                cmp = compare_word_lists(p_toks, t_toks)
                if cmp['is_twin']:
                    twins.append({
                        'pdf': pdf_src['path'],
                        'text': txt_src['path'],
                        'skipped': False,
                        'word_delta': cmp['word_delta'],
                        'overlap': cmp['overlap'],
                        'pdf_newer': bool((pdf_src['mtime'] or 0) > (txt_src['mtime'] or 0)),
                    })
    return twins
