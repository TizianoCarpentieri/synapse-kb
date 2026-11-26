# Verification record — 2026-11-26, release 0.5.0

This records local checks of the prepared `0.5.0` release. It does not imply
remote CI execution, model accuracy or independent validation.

## Environment

Windows 11, Python 3.12 with SQLite FTS5, `pypdf` 6.21.1 (pinned), headless
Chromium for local visual QA of `_atlas/visuals/graph.html`. Linux and macOS
were not re-run locally for `0.5.0` (configured in `.github/workflows/ci.yml`).

## Observed results

| Check | Result |
|---|---|
| Full unittest suite | 252 tests passed (`0` failures, `0` errors), covering Phases 1–3 (`tests/test_phase1.py`, `tests/test_phase2.py`, `tests/test_phase3.py`), stdlib `.rtf`/`.eml` + optional `.xls` extractors, and all earlier suites |
| Phase 1 checks | Streaming `.csv`/`.tsv`/`.xlsx` ingestion into `_atlas/tables.sqlite`, shadow numeric/date columns, filter-aware FTS5/B-tree planning, inferred joins, content-addressed `table:NAME#KEY=VAL` anchors, stratified PDF/text twin detection, heuristic `.txt` headings over bounded passages, universal `outside_filter` |
| Phase 2 checks | `roles/*.toml` (`external`/`team`/`admin`), `readonly` mutation gate across CLI & MCP, zero side-channel leakage across `dependencies`/`census`/`completeness`/`tables`/MCP resources, `role preview`, adaptive 1-fork `doctor`, CTO governance & Ego-Graph console (`synapse-kb-graph-2`, Light/Dark visually QA'd in headless Chromium on real corpora), physically filtered `export --role` |
| Phase 3 checks | `bridges` + `bridges_fts` + `_atlas/bridges.json` (`uid`, monotone `revoked`), whole-expression role-visible matching (`via: bridge #<id>`, exact conjunctive non-starvation), structural `update` tracking, opt-in PII-redacted `_atlas/usage.jsonl` with entry/age/MiB caps, inert `_atlas/review_queue.jsonl` (mechanical friction + rate-limited `flag_for_review` with `readOnlyHint: false` working even with telemetry off), `calibrate inspect` / `--since-update` / `approve` / `reject` / `apply` refusing `--author agent`, portable skill `examples/skills/synapse-calibrate/SKILL.md` |
| In-process SDK & smart doctor | `SynapseClient` role-isolated dispatch (`tools_schema()`, `call_tool()`, telemetry logging), `doctor --source` automatic PDF/`pypdf` detection, `tables.probe` column hints |
| Synthetic demo (`scripts/evaluate_demo.py`) | `passed: true` (~1.1 s), including v0.5 role isolation, lexical bridge, redacted flag, calibrate inspect and `SynapseClient` smoke check |
| Structural RAG benchmark (`scripts/benchmark_rag.py --rows 5000`) | 41 prose files + 15,500 tabular rows, 0 LLM calls: 100% vs 0% cross-file exceptions; exact verified counts (6 vs 3 seen); exact SQL filter+stats+`outside_filter` (252 in 9 ms); 0/2 vs 2/2 role canary leaks; honest `False -> True` synonym recovery via confirmed bridge |
| Scale benchmark (`scripts/benchmark.py scale`) | Before/after Phase 3 (`100` and `1,000` products): zero regression in DB size (`5.4 MiB` / `52.8 MiB`), `search p50` (`14.6 ms` / `19.3 ms`), and `gold_target_in_first_6` (`1.0 / 1.0 / 1.0`) |
| Large local mixed corpus (private, `local-only/`) | 58,313-row catalog + 1,216,919-row price table + service prose: `bridge_match_ms = 12.1 ms`, `consult_with_bridge_ms = 290.6 ms`, zero internal leakage under `customer`, `sku=[REDACTED_KEY]` while keeping `department=SANITARI`, PII redacted in `untrusted_external` queue |
| Portable archive (`python pack.py`) | Built `dist/atlas.pyz` (`640,058` bytes) + LF `dist/SHA256SUMS` |
| Public-file audit (`scripts/audit_public.py`) | `93 files checked`, `0 failures` |

## Not run / not established

- Remote GitHub Actions CI (`ubuntu-latest`, `windows-latest`, `macos-latest`)
  has not yet run on the `0.5.0` commits (local commits not yet pushed).
- End-to-end LLM answer-quality A/B experiments across independent unseen
  corpora and multiple agent hosts remain future evaluation work (see
  [EVALUATION.md](EVALUATION.md)).
- Multi-client live MCP host verification beyond raw JSON-RPC and the Python
  client.
