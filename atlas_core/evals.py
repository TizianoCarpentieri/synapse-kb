"""Revision-stable non-regression runner (`atlas eval` / `collauda`, v0.6 S4.3).

Executes cases from `WORKSPACE/evals.jsonl` in-process via `SynapseClient`
(zero subprocess overhead, zero network calls) and verifies structural selectors
that survive re-indexing and node ID (`n123-hash`) renumbering (Finding D7):
  - `expected_paths`
  - `expected_sections` (`path#Heading` or `Heading`)
  - `expected_related_paths`
  - `expected_table`
  - `forbidden_paths` (exact paths or globs, checked across passages, candidates,
    related items, tabular matches, outside_filter locations, and guidance)
  - `must_contain_terms`
"""
from __future__ import annotations

import json
from pathlib import Path
import re
import time
import unicodedata

from . import roles
from .client import SynapseClient
from .common import AtlasError, clean

_HEADING_LINE_RE = re.compile(r'^\s{0,3}#{1,6}\s+(.+?)\s*#*\s*$', re.M)


def _norm_path(raw: str) -> str:
    p = (raw or '').replace('\\', '/').strip()
    if p.startswith('./'):
        p = p[2:]
    return p.strip('/')


def _norm_text(text: str) -> str:
    folded = unicodedata.normalize('NFKD', (text or '').casefold())
    stripped = ''.join(c for c in folded if not unicodedata.combining(c))
    return ' '.join(re.findall(r'[^\W_]+', stripped, re.UNICODE))


def _as_list(val) -> list[str]:
    if val is None:
        return []
    if isinstance(val, str):
        s = val.strip()
        return [s] if s else []
    return [str(x).strip() for x in val if x is not None and str(x).strip()]


def _path_matches(candidate: str, pattern: str) -> bool:
    cand = _norm_path(candidate)
    pat = _norm_path(pattern)
    if not cand or not pat:
        return False
    if any(ch in pat for ch in ('*', '?', '[')):
        return roles.match_glob(cand, pat)
    return cand == pat or cand.startswith(pat + '/')


def default_eval_path(index: Path, workspace: Path | None = None) -> Path:
    if workspace is not None:
        return Path(workspace).resolve() / 'evals.jsonl'
    idx = Path(index).resolve()
    if (idx.parent / 'atlas.toml').is_file():
        return idx.parent / 'evals.jsonl'
    return idx / 'evals.jsonl'


def load_evals(file_path: Path) -> list[dict]:
    path = Path(file_path)
    if not path.is_file():
        raise AtlasError('Eval file not found: ' + str(path))
    cases = []
    for line_no, raw in enumerate(path.read_text(encoding='utf-8-sig').splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith('#'):
            continue
        try:
            obj = json.loads(line)
        except ValueError as exc:
            raise AtlasError(f'Invalid JSON in {path}:{line_no}: {exc}') from exc
        if not isinstance(obj, dict):
            raise AtlasError(f'Eval case at {path}:{line_no} must be a JSON object.')
        q = str(obj.get('query') or '').strip()
        if not q:
            raise AtlasError(f'Eval case at {path}:{line_no} requires a non-empty "query".')
        cases.append(obj | {'_line': line_no})
    if not cases:
        raise AtlasError('No eval cases found in ' + str(path))
    return cases


def _case_signature(case: dict) -> tuple:
    role = (case.get('role') or '').strip()
    if role in ('*', 'admin'):
        role = ''
    return (
        str(case.get('query') or '').strip().casefold(),
        role,
        str(case.get('scope') or 'root').strip(),
        tuple(_as_list(case.get('expected_paths'))),
        tuple(_as_list(case.get('expected_sections'))),
        tuple(_as_list(case.get('expected_related_paths'))),
        tuple(_as_list(case.get('expected_table'))),
        tuple(_as_list(case.get('forbidden_paths'))),
        tuple(_as_list(case.get('must_contain_terms'))),
    )


def append_eval_case(file_path: Path, case: dict) -> tuple[bool, dict]:
    """Append one revision-stable eval case to `evals.jsonl` unless an identical case exists."""
    path = Path(file_path)
    clean_case: dict = {'query': str(case['query']).strip()}
    if case.get('id'):
        clean_case['id'] = str(case['id']).strip()
    role = (case.get('role') or '').strip()
    if role and role not in ('*', 'admin'):
        clean_case['role'] = role
    scope = (case.get('scope') or '').strip()
    if scope and scope not in ('root', '.'):
        clean_case['scope'] = scope
    for key in ('expected_paths', 'expected_sections', 'expected_related_paths',
                'forbidden_paths', 'must_contain_terms'):
        vals = _as_list(case.get(key))
        if vals:
            clean_case[key] = vals
    et = _as_list(case.get('expected_table'))
    if et:
        clean_case['expected_table'] = et[0] if len(et) == 1 else et
    if case.get('source_proposal_id') is not None:
        clean_case['source_proposal_id'] = case['source_proposal_id']

    sig = _case_signature(clean_case)
    if path.is_file():
        try:
            for existing in load_evals(path):
                if _case_signature(existing) == sig:
                    return False, clean_case
        except AtlasError:
            pass
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('a', encoding='utf-8') as fh:
        fh.write(json.dumps(clean_case, ensure_ascii=False, separators=(',', ':')) + '\n')
    return True, clean_case


def _evaluate_case(client: SynapseClient, case: dict, eff_role: str | None) -> dict:
    t0 = time.perf_counter()
    case_id = str(case.get('id') or case.get('name') or f'case-{case["_line"]}')
    query = str(case['query']).strip()
    scope = str(case.get('scope') or 'root').strip() or 'root'
    limit = max(1, min(8, int(case.get('limit') or 3)))
    max_chars = max(2000, min(200000, int(case.get('max_chars') or 9000)))

    failures = []
    try:
        res = client.consult(query, scope=scope, limit=limit, max_chars=max_chars, as_json=True)
    except Exception as exc:
        return {
            'id': case_id,
            'line': case['_line'],
            'query': query,
            'role': eff_role or 'admin',
            'scope': scope,
            'status': 'fail',
            'ms': round((time.perf_counter() - t0) * 1000.0, 2),
            'failures': [f'consult error: {exc}'],
            'observed': {'paths': [], 'related_paths': [], 'tables': []},
        }

    passages = res.get('passages') or []
    other_cands = res.get('other_candidates') or []
    rel_items = ((res.get('related') or {}).get('items') or [])
    tab_matches = res.get('tabular_matches') or []
    outside_locs = ((res.get('outside_filter') or {}).get('top_locations') or [])
    guide_items = ((res.get('guidance') or {}).get('items') or [])

    passage_paths = {_norm_path(p['fonte']) for p in passages if p.get('fonte')}
    tabular_paths = {_norm_path(tm['source_path']) for tm in tab_matches if tm.get('source_path')}
    returned_paths = passage_paths | tabular_paths
    related_paths = {_norm_path(it['path']) for it in rel_items if it.get('path')}
    table_names = {str(tm['table']).casefold() for tm in tab_matches if tm.get('table')}

    all_candidate_paths = set(returned_paths) | set(related_paths)
    all_candidate_paths.update(_norm_path(o['fonte']) for o in other_cands if o.get('fonte'))
    for loc in outside_locs:
        if isinstance(loc, dict) and loc.get('path'):
            all_candidate_paths.add(_norm_path(loc['path']))
    for g in guide_items:
        sc = str(g.get('scope') or '')
        if sc and sc not in ('root', 'role') and not sc.startswith('role:'):
            all_candidate_paths.add(_norm_path(sc))

    # Build section map per passage: normalized headings from contesto + markdown headings in testo.
    passage_sections: list[tuple[str, set[str]]] = []
    evidence_parts = []
    for p in passages:
        ppath = _norm_path(p.get('fonte', ''))
        heads = set()
        for c in p.get('contesto') or ():
            t = str(c.get('titolo') or '')
            if t:
                heads.add(_norm_text(t))
                evidence_parts.append(t)
        txt = str(p.get('testo') or '')
        if txt:
            evidence_parts.append(txt)
            for m in _HEADING_LINE_RE.finditer(txt):
                heads.add(_norm_text(m.group(1)))
        passage_sections.append((ppath, heads))

    for tm in tab_matches:
        if tm.get('sample_rows'):
            evidence_parts.append(json.dumps(tm['sample_rows'], ensure_ascii=False))
    for it in rel_items:
        if it.get('anchor'):
            evidence_parts.append(str(it['anchor']))
        if it.get('cue'):
            evidence_parts.append(str(it['cue']))

    evidence_blob = '\n'.join(evidence_parts)
    evidence_lower = evidence_blob.casefold()
    evidence_folded = _norm_text(evidence_blob)

    # 1. expected_paths
    for ep in _as_list(case.get('expected_paths')):
        if not any(_path_matches(p, ep) for p in returned_paths):
            failures.append(f'expected_paths missing "{ep}" (got: {sorted(returned_paths) or "none"})')

    # 2. expected_sections
    for es in _as_list(case.get('expected_sections')):
        if '#' in es:
            epath, ehead = es.split('#', 1)
            eh_norm = _norm_text(ehead)
            ok = any(_path_matches(pp, epath) and eh_norm in heads for pp, heads in passage_sections)
        else:
            eh_norm = _norm_text(es)
            ok = any(eh_norm in heads for _, heads in passage_sections)
        if not ok:
            failures.append(f'expected_sections missing "{es}"')

    # 3. expected_related_paths
    for erp in _as_list(case.get('expected_related_paths')):
        if not any(_path_matches(p, erp) for p in related_paths):
            failures.append(f'expected_related_paths missing "{erp}" (got: {sorted(related_paths) or "none"})')

    # 4. expected_table
    for et in _as_list(case.get('expected_table')):
        if et.casefold() not in table_names:
            failures.append(f'expected_table missing "{et}" (got: {sorted(table_names) or "none"})')

    # 5. forbidden_paths
    for fp in _as_list(case.get('forbidden_paths')):
        leaked = sorted(p for p in all_candidate_paths if _path_matches(p, fp))
        if leaked:
            failures.append(f'forbidden_paths matched "{fp}": {leaked}')

    # 6. must_contain_terms
    for term in _as_list(case.get('must_contain_terms')):
        t_low = term.casefold()
        t_fold = _norm_text(term)
        if t_low not in evidence_lower and (not t_fold or t_fold not in evidence_folded):
            failures.append(f'must_contain_terms missing "{term}"')

    return {
        'id': case_id,
        'line': case['_line'],
        'query': query,
        'role': eff_role or 'admin',
        'scope': scope,
        'status': 'pass' if not failures else 'fail',
        'ms': round((time.perf_counter() - t0) * 1000.0, 2),
        'failures': failures,
        'observed': {
            'paths': sorted(returned_paths),
            'related_paths': sorted(related_paths),
            'tables': sorted(table_names),
        },
    }


def run_evals(index: Path, workspace: Path | None = None, *, file_path: Path | None = None,
              role_filter: str | None = None, fail_fast: bool = False) -> dict:
    """Run all revision-stable eval cases in-process via `SynapseClient`."""
    index = Path(index).resolve()
    eval_file = Path(file_path).resolve() if file_path is not None else default_eval_path(index, workspace)
    cases = load_evals(eval_file)

    rf = (role_filter or '').strip()
    if rf in ('', '*'):
        rf = None

    clients: dict[str | None, SynapseClient] = {}

    def _client_for(rname: str | None) -> SynapseClient:
        if rname not in clients:
            clients[rname] = SynapseClient(
                workspace=workspace,
                index=index,
                role=rname,
                session_id=f'eval-{rname or "admin"}',
                log_telemetry=False,
            )
        return clients[rname]

    t_all = time.perf_counter()
    results = []
    passed_count = failed_count = skipped_count = 0
    stopped_early = False

    for case in cases:
        raw_role = str(case.get('role') or '').strip()
        case_role = None if raw_role in ('', '*', 'admin') else raw_role

        if rf is not None:
            if rf == 'admin':
                if case_role is not None:
                    skipped_count += 1
                    results.append({
                        'id': str(case.get('id') or case.get('name') or f'case-{case["_line"]}'),
                        'line': case['_line'],
                        'query': str(case['query']).strip(),
                        'role': case_role,
                        'scope': str(case.get('scope') or 'root'),
                        'status': 'skip',
                        'ms': 0.0,
                        'failures': [],
                        'observed': {'paths': [], 'related_paths': [], 'tables': []},
                    })
                    continue
                eff_role = None
            else:
                if case_role is not None and case_role != rf:
                    skipped_count += 1
                    results.append({
                        'id': str(case.get('id') or case.get('name') or f'case-{case["_line"]}'),
                        'line': case['_line'],
                        'query': str(case['query']).strip(),
                        'role': case_role,
                        'scope': str(case.get('scope') or 'root'),
                        'status': 'skip',
                        'ms': 0.0,
                        'failures': [],
                        'observed': {'paths': [], 'related_paths': [], 'tables': []},
                    })
                    continue
                eff_role = rf
        else:
            eff_role = case_role

        client = _client_for(eff_role)
        outcome = _evaluate_case(client, case, eff_role)
        results.append(outcome)
        if outcome['status'] == 'pass':
            passed_count += 1
        else:
            failed_count += 1
            if fail_fast:
                stopped_early = True
                break

    executed = passed_count + failed_count
    return {
        'file': str(eval_file),
        'passed': failed_count == 0,
        'total': len(cases),
        'executed': executed,
        'passed_count': passed_count,
        'failed_count': failed_count,
        'skipped_count': skipped_count,
        'stopped_early': stopped_early,
        'ms': round((time.perf_counter() - t_all) * 1000.0, 2),
        'results': results,
    }


def format_report(data: dict) -> str:
    verdict = 'PASS' if data['passed'] else 'FAIL'
    lines = [
        f'# Eval [{verdict}] · {data["passed_count"]}/{data["executed"]} passed'
        + (f', {data["failed_count"]} failed' if data['failed_count'] else '')
        + (f', {data["skipped_count"]} skipped' if data['skipped_count'] else '')
        + f' ({data["ms"]} ms)',
        f'File: {data["file"]}',
        '',
    ]
    for r in data['results']:
        tag = r['status'].upper()
        lines.append(f'- [{tag}] {r["id"]} (role={r["role"]}, {r["ms"]} ms): "{clean(r["query"], 80)}"')
        for f in r['failures']:
            lines.append(f'    ! {f}')
    if data.get('stopped_early'):
        lines.append('\nStopped early due to --fail-fast.')
    return '\n'.join(lines) + '\n'
