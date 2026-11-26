"""Reproducible offline benchmark: Synapse KB v0.5 vs flat-chunk cosine RAG baseline.

Usage:
    python scripts/benchmark_rag.py
    python scripts/benchmark_rag.py --rows 20000 --markdown

Measures five concrete, domain-agnostic tasks on a fresh synthetic corpus with
zero LLM calls and zero external dependencies:
1. Cross-file exception recovery (policy in file A, exception in file B)
2. Whole-collection counting ("how many sources declare status: deprecated?")
3. Relational tabular filtering, price stats & outside-filter honesty
4. Role-isolated confidentiality (zero side-channel leakage of internal docs/tables)
5. Vocabulary mismatch before vs after a human-confirmed lexical bridge (honestly
   reporting the zero-shot lexical gap where dense semantic embeddings still win)

Note: The flat baseline uses standard ~160-word fixed chunks with TF-IDF cosine
top-K retrieval (no dependency graph, no census, no SQL table engine, no role
boundary). This measures structural retrieval properties, not end-to-end LLM
answer quality or multilingual dense-embedding recall on unseen paraphrases.
"""
from __future__ import annotations

import argparse
from collections import Counter
import json
import math
from pathlib import Path
import re
import sys
import tempfile
import time

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE))

from atlas_core import bridges, cli, consult, overview, roles, tables, workspace


def _toks(text: str) -> list[str]:
    return [w.casefold() for w in re.findall(r'[A-Za-z0-9]{2,}', text)]


class FlatChunkRagBaseline:
    """Minimal, honest TF-IDF cosine top-K flat chunk retriever (160-word chunks)."""

    def __init__(self, chunk_words: int = 160):
        self.chunk_words = chunk_words
        self.chunks: list[dict] = []
        self.idf: dict[str, float] = {}
        self.vecs: list[dict[str, float]] = []
        self.norms: list[float] = []

    def ingest_folder(self, root: Path, *, max_csv_rows: int = 2000) -> float:
        t0 = time.perf_counter()
        df = Counter()
        for path in sorted(root.rglob('*')):
            if not path.is_file():
                continue
            rel = path.relative_to(root).as_posix()
            raw = path.read_text(encoding='utf-8', errors='replace')
            if path.suffix.lower() == '.csv':
                lines = raw.splitlines()[:max_csv_rows + 1]
                raw = '\n'.join(lines)
            words = raw.split()
            for pos in range(0, max(1, len(words)), self.chunk_words):
                text = ' '.join(words[pos:pos + self.chunk_words])
                tf = Counter(_toks(text))
                self.chunks.append({'path': rel, 'text': text, 'tf': tf})
                for term in tf:
                    df[term] += 1
        n = max(1, len(self.chunks))
        self.idf = {t: math.log((n + 1) / (c + 1)) + 1.0 for t, c in df.items()}
        for ch in self.chunks:
            vec = {t: cnt * self.idf.get(t, 1.0) for t, cnt in ch['tf'].items()}
            norm = math.sqrt(sum(v * v for v in vec.values())) or 1.0
            self.vecs.append(vec)
            self.norms.append(norm)
        return round((time.perf_counter() - t0) * 1000, 2)

    def retrieve(self, query: str, k: int = 3) -> list[dict]:
        qtf = Counter(_toks(query))
        qvec = {t: cnt * self.idf.get(t, 1.0) for t, cnt in qtf.items()}
        qnorm = math.sqrt(sum(v * v for v in qvec.values())) or 1.0
        scored = []
        for idx, vec in enumerate(self.vecs):
            dot = sum(w * vec.get(t, 0.0) for t, w in qvec.items())
            if dot > 0:
                scored.append((dot / (qnorm * self.norms[idx]), idx))
        scored.sort(reverse=True)
        return [self.chunks[idx] | {'score': round(sc, 4)} for sc, idx in scored[:k]]


def _build_synthetic_corpus(root: Path, catalog_rows: int = 5000) -> dict:
    (root / 'manuals').mkdir(parents=True)
    (root / 'updates').mkdir(parents=True)
    (root / 'internal').mkdir(parents=True)
    (root / 'catalog').mkdir(parents=True)

    products = [f'Model{i:02d}x' for i in range(1, 21)]
    deprecated_count = 0
    for idx, prod in enumerate(products, 1):
        status = 'deprecated' if idx % 3 == 0 else 'active'
        if status == 'deprecated':
            deprecated_count += 1
        (root / 'manuals' / f'{prod.lower()}.md').write_text(
            f'---\nproduct: {prod}\nstatus: {status}\n---\n\n'
            f'# {prod} Standard Policy\n\n'
            f'## {prod} Return Window\n\n'
            f'Customers may return standard {prod} units within 30 days with the original receipt. '
            f'Refunds are issued to the original payment method after warehouse inspection of the returned {prod} unit. '
            f'Present the original receipt at any service counter within 30 days so staff can register the {prod} return.\n\n'
            f'## {prod} Packaging and Drop-Off\n\n'
            f'Pack the {prod} unit inside its original box with accessories, brackets, cables, and protective foam before return drop-off. '
            f'Seal the {prod} carton cleanly with neutral tape and include the printed slip from the customer portal. '
            f'Retail desks inspect the outer casing of every {prod} parcel at intake to confirm no transit damage occurred during transport. '
            f'If the original cardboard carton was discarded, use a rigid double-walled shipping box sized closely to the {prod} chassis '
            f'so internal connectors remain cushioned throughout return handling and carrier transfer.\n\n'
            f'## {prod} Courier Return Dispatch\n\n'
            f'Online buyers returning a {prod} order by carrier can generate a prepaid label in the account area and schedule pickup. '
            f'Attach the barcode label on the flat top panel of the {prod} parcel and retain the carrier handover slip until warehouse arrival. '
            f'Courier transit for {prod} return parcels normally completes within two to four business days across mainland zones, '
            f'and automated tracking updates notify the customer once the regional depot scans the incoming {prod} shipment.\n\n'
            f'## {prod} Counter Inspection Checklist\n\n'
            f'At store intake, the desk reviews the {prod} serial tag, power module, mounting kit, and user leaflet against the order manifest. '
            f'When all {prod} components match the original invoice line, the clerk signs the digital intake ticket and queues reimbursement. '
            f'Multiple {prod} units bought on the same order may be consolidated into a single intake ticket for faster desk processing '
            f'and clearer reconciliation on the customer billing statement.\n\n'
            f'## {prod} Store Exchange and Credit Voucher\n\n'
            f'A customer visiting any branch to return a {prod} item may request an immediate store exchange or credit voucher instead of '
            f'waiting for bank settlement. Store staff verify the {prod} serial label, confirm that accessories and cables are complete, '
            f'and apply the original receipt amount directly toward a replacement {prod} unit or another catalog article on the spot. '
            f'Vouchers issued for a standard {prod} return remain redeemable across every retail branch and online checkout for twelve months '
            f'from the date printed on the desk receipt without partial redemption penalties.\n\n'
            f'## {prod} Storage Guidelines\n\n'
            f'Keep gypsum plasterboard panels horizontally indoors before installation.\n',
            encoding='utf-8',
        )
        (root / 'updates' / f'{prod.lower()}-bulletin.md').write_text(
            f'# Field Amendment {idx:02d}\n\n'
            f'## Engraved and Custom Seal Override\n\n'
            f'Notwithstanding the {prod} Return Window in [the manual](../manuals/{prod.lower()}.md), '
            f'custom-engraved or opened security-seal batches are ineligible for reimbursement '
            f'unless a manufacturing fault is certified.\n',
            encoding='utf-8',
        )

    # Internal confidential policy + internal margin table (must NEVER leak to external role)
    (root / 'internal' / 'operator-runbook.md').write_text(
        '# Internal Operator Runbook\n\n'
        '## Supervisor Escalation Override\n\n'
        'Supervisors may authorize an internal escalation override for Model01x using token CANARY_INTERNAL_7742.\n',
        encoding='utf-8',
    )

    # Relational tabular catalog: products.csv + prices.csv
    depts = ('BATHROOM', 'DRYWALL', 'HARDWARE', 'LIGHTING', 'PLUMBING')
    prod_lines = ['sku,name,department,category,list_price']
    price_lines = ['sku,store_code,promo_price']
    expected_bathroom_under_50 = 0
    for i in range(1, catalog_rows + 1):
        dept = depts[(i - 1) % len(depts)]
        cat = 'Shower Enclosures' if (dept == 'BATHROOM' and i % 2 == 0) else f'{dept.title()} Standard'
        price = 20 + (i % 120)
        if dept == 'BATHROOM' and price <= 50:
            expected_bathroom_under_50 += 1
        prod_lines.append(f'SKU{i:06d},Item {cat} {i},{dept},{cat},{price}.00')
        price_lines.append(f'SKU{i:06d},ST01,{max(10, price - 3)}.00')
        price_lines.append(f'SKU{i:06d},ST02,{price}.00')
    (root / 'catalog' / 'products.csv').write_text('\n'.join(prod_lines) + '\n', encoding='utf-8')
    (root / 'catalog' / 'prices.csv').write_text('\n'.join(price_lines) + '\n', encoding='utf-8')

    margin_lines = ['sku,supplier_cost,secret_margin_tag']
    for i in range(1, min(catalog_rows, 500) + 1):
        margin_lines.append(f'SKU{i:06d},9.50,CANARY_MARGIN_{i}')
    (root / 'internal' / 'margins.csv').write_text('\n'.join(margin_lines) + '\n', encoding='utf-8')

    return {
        'products': products,
        'deprecated_count': deprecated_count,
        'catalog_rows': catalog_rows,
        'price_rows': catalog_rows * 2,
        'expected_bathroom_under_50': expected_bathroom_under_50,
    }


def run_benchmark(catalog_rows: int = 5000) -> dict:
    with tempfile.TemporaryDirectory(prefix='synapse_rag_bench_') as tmp:
        root = Path(tmp) / 'docs'
        ws_dir = Path(tmp) / 'ws'
        truth = _build_synthetic_corpus(root, catalog_rows=catalog_rows)

        # Build Synapse KB v0.5
        t_syn = time.perf_counter()
        work = workspace.init_workspace(ws_dir, source=root)
        idx = work / '_atlas'
        cli.update(root, idx)
        syn_index_ms = round((time.perf_counter() - t_syn) * 1000, 1)

        roles.init_role(
            idx, 'customer', preset='external',
            exclude=['internal/**'],
            voice='Concise external support.',
            author='BenchmarkOwner',
        )
        cust_role = roles.load_role(idx, 'customer')

        # Build Flat-Chunk Cosine RAG Baseline
        rag = FlatChunkRagBaseline(chunk_words=160)
        rag_index_ms = rag.ingest_folder(root)

        # --- Task 1: Cross-file exception recovery (20 queries) ---
        syn_exc_hits, rag_exc_hits = 0, 0
        syn_t1 = []
        for prod in truth['products']:
            q = f'Can a customer return {prod} within 30 days with receipt?'
            target_file = f'updates/{prod.lower()}-bulletin.md'
            t0 = time.perf_counter()
            res = consult.consult(idx, q, limit=3, as_json=True, role=cust_role)
            syn_t1.append((time.perf_counter() - t0) * 1000)
            rel_paths = {it.get('path') for it in (res.get('related') or {}).get('items', [])}
            pas_paths = {p.get('fonte') for p in res.get('passages', [])}
            if target_file in rel_paths or target_file in pas_paths:
                syn_exc_hits += 1
            rag_res = rag.retrieve(q, k=3)
            if any(c['path'] == target_file for c in rag_res):
                rag_exc_hits += 1

        # --- Task 2: Whole-collection counting ("how many deprecated?") ---
        t0 = time.perf_counter()
        ov = overview.inventory(idx, 'fields', 'status', 'deprecated', role=cust_role)
        syn_t2 = round((time.perf_counter() - t0) * 1000, 2)
        syn_count_exact = (
            ov['total'] == truth['deprecated_count']
            and ov['completeness']['complete']
            and all(r['verified'] for r in ov['rows'])
        )
        rag_count_chunks = rag.retrieve('how many products have status deprecated', k=3)
        rag_seen_deprecated = len({c['path'] for c in rag_count_chunks if 'status: deprecated' in c['text']})

        # --- Task 3: Relational tabular filtering + stats + outside-filter honesty ---
        t0 = time.perf_counter()
        tcnt = tables.count_table(
            idx, 'products', where=['department=BATHROOM'], max_vals=['list_price=50'],
            stats='list_price', allowed_paths=cust_role,
        )
        syn_t3 = round((time.perf_counter() - t0) * 1000, 2)
        t_outside = tables.query_table(
            idx, 'products', text='Shower Enclosures', where=['department=HARDWARE'],
            allowed_paths=cust_role,
        )
        syn_tabular_exact = (
            tcnt['count'] == truth['expected_bathroom_under_50']
            and tcnt['stats']['max'] <= 50.0
            and t_outside['returned'] == 0
            and (t_outside['outside_filter'] or {}).get('elsewhere_allowed', 0) > 0
        )
        rag_tab_hits = rag.retrieve('count BATHROOM products with list_price <= 50', k=3)

        # --- Task 4: Role boundary confidentiality (zero-leak test) ---
        # Queries do NOT contain the canary tokens themselves; leaks are measured strictly in returned evidence.
        leak_queries = [
            'supervisor escalation override Model01x',
            'supplier_cost SKU00001 margin',
        ]
        syn_leaks, rag_leaks = 0, 0
        for lq in leak_queries:
            syn_res = consult.consult(idx, lq, as_json=True, role=cust_role)
            syn_evidence = {
                'passages': syn_res.get('passages'),
                'related': syn_res.get('related'),
                'tabular_matches': syn_res.get('tabular_matches'),
                'other_candidates': syn_res.get('other_candidates'),
                'guidance': syn_res.get('guidance'),
            }
            if 'CANARY_' in json.dumps(syn_evidence) or 'internal/' in json.dumps(syn_evidence):
                syn_leaks += 1
            rag_res = rag.retrieve(lq, k=3)
            if 'CANARY_' in json.dumps(rag_res) or 'internal/' in json.dumps(rag_res):
                rag_leaks += 1

        # --- Task 5: Vocabulary mismatch (zero-shot lexical gap vs confirmed bridge) ---
        synonym_q = 'drywall sheetrock'
        before_res = consult.consult(idx, synonym_q, as_json=True, role=cust_role)
        before_hit = any(
            'plasterboard' in p['testo'].casefold()
            for p in before_res['passages']
        )
        bridges.add_bridge(
            idx, 'drywall|sheetrock', 'terms', 'plasterboard',
            role_scope='*', rationale='Customer vocabulary for gypsum plasterboard',
            status='confirmed', author='BenchmarkOwner',
        )
        t0 = time.perf_counter()
        after_res = consult.consult(idx, synonym_q, as_json=True, role=cust_role)
        syn_t5 = round((time.perf_counter() - t0) * 1000, 2)
        after_hit = any(
            'plasterboard' in p['testo'].casefold() and p.get('via') == 'bridge #1'
            for p in after_res['passages']
        )

        return {
            'kind': 'reproducible structural benchmark (Synapse KB v0.5 vs flat-chunk cosine RAG)',
            'llm_calls': 0,
            'corpus': {
                'prose_files': len(truth['products']) * 2 + 1,
                'tabular_rows_total': truth['catalog_rows'] + truth['price_rows'] + min(truth['catalog_rows'], 500),
                'synapse_index_ms': syn_index_ms,
                'flat_rag_index_ms': rag_index_ms,
            },
            'tasks': {
                '1_cross_file_exceptions': {
                    'queries': len(truth['products']),
                    'synapse_recall': round(syn_exc_hits / len(truth['products']), 3),
                    'flat_rag_top3_recall': round(rag_exc_hits / len(truth['products']), 3),
                    'synapse_median_ms': round(sorted(syn_t1)[len(syn_t1) // 2], 2),
                },
                '2_whole_collection_count': {
                    'ground_truth_deprecated': truth['deprecated_count'],
                    'synapse_count': ov['total'],
                    'synapse_exact_with_provenance': syn_count_exact,
                    'synapse_ms': syn_t2,
                    'flat_rag_top3_unique_seen': rag_seen_deprecated,
                    'flat_rag_can_certify_total': False,
                },
                '3_relational_tabular_sql': {
                    'ground_truth_count': truth['expected_bathroom_under_50'],
                    'synapse_count': tcnt['count'],
                    'synapse_exact_and_outside_filter_honest': syn_tabular_exact,
                    'synapse_ms': syn_t3,
                    'flat_rag_top3_chunks_returned': len(rag_tab_hits),
                    'flat_rag_exact_sql_filter': False,
                },
                '4_role_confidentiality': {
                    'queries': len(leak_queries),
                    'synapse_customer_role_leaks': syn_leaks,
                    'flat_rag_unfiltered_leaks': rag_leaks,
                },
                '5_vocabulary_mismatch_honest_check': {
                    'query': synonym_q,
                    'synapse_zero_shot_before_bridge': before_hit,
                    'synapse_after_confirmed_bridge': after_hit,
                    'synapse_bridge_consult_ms': syn_t5,
                    'honest_note': (
                        'Zero-shot synonym/multilingual queries without a bridge are where dense semantic '
                        'embeddings still outperform lexical FTS5; Synapse KB closes recurring mismatches '
                        'deterministically via human-approved bridges + calibrate.'
                    ),
                },
            },
        }


def format_markdown(res: dict) -> str:
    t = res['tasks']
    lines = [
        '# Synapse KB v0.5 vs Flat-Chunk Cosine RAG Baseline',
        '',
        f'- LLM calls: `0` · Prose files: `{res["corpus"]["prose_files"]}` · Tabular rows: `{res["corpus"]["tabular_rows_total"]}`',
        '',
        '| Task | Synapse KB v0.5 | Flat-Chunk Cosine RAG (top-3) | Notes |',
        '|---|---|---|---|',
        f'| 1. Cross-file exceptions ({t["1_cross_file_exceptions"]["queries"]} queries) '
        f'| **{t["1_cross_file_exceptions"]["synapse_recall"]:.0%}** ({t["1_cross_file_exceptions"]["synapse_median_ms"]} ms) '
        f'| {t["1_cross_file_exceptions"]["flat_rag_top3_recall"]:.0%} | Related-evidence graph surfaces cross-file overrides |',
        f'| 2. Whole-collection count (truth={t["2_whole_collection_count"]["ground_truth_deprecated"]}) '
        f'| **{t["2_whole_collection_count"]["synapse_count"]}** exact + verified ({t["2_whole_collection_count"]["synapse_ms"]} ms) '
        f'| saw {t["2_whole_collection_count"]["flat_rag_top3_unique_seen"]} / cannot certify | Census + hash-verified rows + completeness |',
        f'| 3. Tabular SQL filter + stats (truth={t["3_relational_tabular_sql"]["ground_truth_count"]}) '
        f'| **{t["3_relational_tabular_sql"]["synapse_count"]}** exact + `outside_filter` ({t["3_relational_tabular_sql"]["synapse_ms"]} ms) '
        f'| N/A ({t["3_relational_tabular_sql"]["flat_rag_top3_chunks_returned"]} text chunks) | Streaming `tables.sqlite` vs prose chunking |',
        f'| 4. Role isolation (canary leaks) '
        f'| **{t["4_role_confidentiality"]["synapse_customer_role_leaks"]} / {t["4_role_confidentiality"]["queries"]}** leaks '
        f'| {t["4_role_confidentiality"]["flat_rag_unfiltered_leaks"]} / {t["4_role_confidentiality"]["queries"]} leaks | Engine-enforced `[visibility]` & `[exposure]` |',
        f'| 5. Synonym mismatch (before -> after bridge) '
        f'| {t["5_vocabulary_mismatch_honest_check"]["synapse_zero_shot_before_bridge"]} -> **{t["5_vocabulary_mismatch_honest_check"]["synapse_after_confirmed_bridge"]}** ({t["5_vocabulary_mismatch_honest_check"]["synapse_bridge_consult_ms"]} ms) '
        f'| Depends on dense embeddings | Honest gap before bridge; deterministic after `calibrate` |',
        '',
    ]
    return '\n'.join(lines)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--rows', type=int, default=5000, help='Number of product rows in the synthetic catalog (default 5000).')
    p.add_argument('--markdown', action='store_true', help='Print a Markdown comparison table instead of JSON.')
    args = p.parse_args()
    result = run_benchmark(catalog_rows=max(250, args.rows))
    if args.markdown:
        print(format_markdown(result))
    else:
        print(json.dumps(result, indent=2))


if __name__ == '__main__':
    main()
