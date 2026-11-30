# PROJECT_INDEX.md — Entry map for `synapse-kb`

Quick map of the `synapse-kb` repository (`v0.5.0` + post-release A/B optimizations). Read [AGENTS.md](AGENTS.md) before modifying code or guiding a user through workspace setup.

## Root documents

| Document | When to read it |
| --- | --- |
| [AGENTS.md](AGENTS.md) | Agent entry point: guided onboarding flow (`Step 0–8`), invariants, equality checks, and verification commands before closing changes. |
| [README.md](README.md) · [README.it.md](README.it.md) | Public overview (English / Italian), 30-second quickstart, RAG benchmark comparison, and v0.5 highlights. |
| [CHANGELOG.md](CHANGELOG.md) | Release history (`0.5.0` and `Unreleased` A/B latency/token/graph improvements). |
| [AB_BENCHMARK_NOTES.md](AB_BENCHMARK_NOTES.md) | Anonymized Round 1 vs Round 2 field A/B evaluation (Synapse KB vs raw filesystem harness), measured metrics, and prioritized backlog for the next engineering iteration. |
| [SECURITY.md](SECURITY.md) · [CONTRIBUTING.md](CONTRIBUTING.md) · [GOVERNANCE.md](GOVERNANCE.md) | Threat model, role isolation boundaries, contribution guidelines, and project governance. |

## Documentation (`docs/`)

| Document | Role |
| --- | --- |
| [docs/OVERVIEW.md](docs/OVERVIEW.md) | High-level conceptual model: sources, passages, lenses, readings, insights, precedents, and verifiable counts. |
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | Engine layout, SQLite schemas (`atlas.sqlite`, `tables.sqlite`), WAL concurrency, and module boundaries. |
| [docs/DESIGN_V05.md](docs/DESIGN_V05.md) | Implemented v0.5 specification: streaming tabular engine, consultation roles, lexical bridges, redacted telemetry, and calibration. |
| [docs/DESIGN_V06.md](docs/DESIGN_V06.md) | v0.6 surgical spec (**`S1`–`S4` & `S5.1` implemented**; **`S5.2` Round 3 MCP A/B open**), verified code findings (`D1–D13`), anti-scope-creep boundaries, and evidence-gated `v0.7+` reserve. |
| [docs/CLI.md](docs/CLI.md) · [docs/CONTRACT.md](docs/CONTRACT.md) | Complete CLI / Italian-English alias reference, MCP tool list, and output/compatibility contracts. |
| [docs/ONBOARDING.md](docs/ONBOARDING.md) · [docs/FORMATS.md](docs/FORMATS.md) | Step-by-step workspace onboarding and supported file extractors (stdlib + optional `pypdf` / `xlrd`). |
| [docs/EVOLUTION.md](docs/EVOLUTION.md) · [docs/ROADMAP.md](docs/ROADMAP.md) | Architectural evolution, invariants, and planned reliability/adoption milestones. |
| [docs/EVALUATION.md](docs/EVALUATION.md) · [docs/TEST_REPORT.md](docs/TEST_REPORT.md) | Evaluation methodology and recorded verification runs. |
| [docs/LIMITATIONS.md](docs/LIMITATIONS.md) · [docs/PUBLISHING.md](docs/PUBLISHING.md) | Explicit engineering boundaries and release packaging checklist. |

## Code, tests, and tooling

| Path | Role |
| --- | --- |
| [atlas.py](atlas.py) · [pack.py](pack.py) | CLI entry point and portable zipapp builder (`dist/atlas.pyz`). |
| [atlas_core/](atlas_core/) | Core Python engine: `index.py`, `extract.py`, `tables.py`, `graph.py`, `view.py`, `consult.py`, `overview.py`, `memory.py`, `readings.py`, `roles.py`, `bridges.py`, `calibrate.py`, `evals.py`, `telemetry.py`, `guides.py`, `visuals.py`, `workspace.py`, `client.py`, `mcp_server.py`, `cli.py`. |
| [tests/](tests/) | Deterministic synthetic unit/integration test suite (currently 298 tests). |
| [scripts/](scripts/) | Verification and benchmark runners: `audit_public.py`, `evaluate_demo.py`, `benchmark.py`, `benchmark_rag.py`. |
| [examples/](examples/) · [schemas/](schemas/) | Sample lenses, portable pre-production and calibration skills (`examples/skills/synapse-architect/SKILL.md`, `examples/skills/synapse-calibrate/SKILL.md`), and JSON schemas. |

## Verification commands

```sh
python pack.py
python -m unittest discover -v
python scripts/evaluate_demo.py
python scripts/audit_public.py
python scripts/benchmark.py scale      # run before and after indexing/graph/memory changes (needs comfortable RAM)
python scripts/benchmark_rag.py --markdown
```
