# Synapse KB v0.6 Design Specification — Surgical Plan & `v0.7+` Reserve

> **Status:** In progress — **`Step 1 (S1)`** (`S1.1`–`S1.5`), **`Step 2 (S2)`** (`graph.py` Policy `v4`), **`Step 3 (S3)`** (`S3.1`–`S3.3`), **`Step 4 (S4)`** (`S4.1`–`S4.3`), and **`Step 5.1 (S5.1)`** (`synapse-architect` skill) **implemented** (branch `feat/v06-s5`); **`S5.2` (Round 3 MCP A/B field measurement) remains open**. Grounded in `v0.5.0` + post-release commit `94db118`, field A/B findings ([AB_BENCHMARK_NOTES.md](../AB_BENCHMARK_NOTES.md)), and direct code audits of `atlas_core/`.

---

## 1. Product Boundaries & Anti-Scope-Creep Guardrails

Synapse KB wins as a **local, deterministic, role-isolated evidence engine** for multi-role operational, call-center, and voice (`STT -> LLM -> TTS`) workloads — not as a replacement for `rg` on small personal repos and not as a monolithic hosted platform.

### Permanent Non-Goals for `atlas_core/`

1. **No custom HTTP/SSE web server with home-grown authentication (`http_server.py`):** production TLS, bearer auth, rate limiting, and request routing belong to the host gateway/backend (FastAPI, Node, voice orchestrator), which imports [`SynapseClient`](../atlas_core/client.py) in-process at native SQLite latency.
2. **No embedded vector DB (`vectors.sqlite`) or engine HTTP calls to embedding/LLM APIs:** `atlas_core/` preserves `engine_network_calls = 0`, Python 3.11+ stdlib portability (`dist/atlas.pyz`), and 4 GiB RAM compatibility. Any future external dense retriever belongs behind an optional in-process Python hook on `SynapseClient` (`v0.7+`, see §5).
3. **No parallel `directives` subsystem duplicating `guides/` and `roles/`:** temporary operational alerts belong inside the existing owner-guidance model (`guides/` and `roles/<name>.md`) with UTC expiry and uniform hot-reload.
4. **No live-monitoring 5th tab inside static `graph.html` and no DPO/RLHF export pipeline:** [`visuals.py`](../atlas_core/visuals.py) renders a bounded static topology/governance snapshot (and `export --role` must never risk leaking operational telemetry). Live 7/30-day audit stats belong to CLI/JSON queries over `_atlas/telemetry.sqlite`.

### Complexity Budget for `v0.6.0`

- **SQLite databases:** at most 3 with crisp boundaries — `atlas.sqlite` (knowledge/index/events), `tables.sqlite` (streaming tabular data), and `telemetry.sqlite` (optional WAL query/error/review log replacing `O(N)` JSONL rewrites).
- **New mandatory dependencies:** `0` (`pypdf` and `xlrd` remain the only optional extractors).
- **New MCP consultation tools:** `0` (net reduction to 6 tools under `--toolset minimal`).
- **Migration from `v0.5.0`:** idempotent, in-place SQLite schema upgrades reading existing `_atlas/testi/*.txt` caches — **zero re-extraction** of PDF/XLSX sources.

---

## 2. Verified Code Findings Driving `v0.6.0`

All items below were verified directly against `atlas_core/` (commit `0f56b8b`):

| ID | Owning module | Verified issue | Planned fix |
|---|---|---|---|
| **D1** | [`index.py`](../atlas_core/index.py), [`view.py`](../atlas_core/view.py) | FTS5 indexes ~160-word leaf passages; two terms in the same logical section on adjacent passages miss `AND` (conjunctive split). Unbounded section indexing would dilute BM25 on headingless files. | `S3.1` — `search_sections` FTS5 over bounded section windows (`2..4` passages, or sliding 2-passage seam windows for longer sections), with SQLite `< 3.43` safe delete handling (**R4**). |
| **D4** | [`memory.py`](../atlas_core/memory.py), [`roles.py`](../atlas_core/roles.py) | `manual_edges` (from `link`) are filtered via `role.allows_note(note)`. Because preset `external` sets `notes = False`, explicit links between two public documents are hidden from external roles. Meanwhile `annotate --collega A --verso B` also writes into `manual_edges` with note `title`/`body`. | `S1.5` — `[exposure].explicit_links = "visible_only"` (default on `external`), exposing only **confirmed structural** links (`eccezione_deroga`, `prerequisito_vincolo`, `biforcazione_caso`, `ambito_applicazione`, `sostituzione_versione`) with both endpoints visible, stripping note `title`/`body` when `notes = False` (**R2**). |
| **D5** | [`telemetry.py`](../atlas_core/telemetry.py) | Once `usage.jsonl` hits `max_entries` (10,000), every consultation reads, parses, and atomically rewrites the entire file under `.telemetry.lock` (`O(N)` per query). | `S4.1` — minimal `_atlas/telemetry.sqlite` (WAL, 3 tables: `queries`, `errors`, `review_queue`) with amortized pruning and strict opt-in write gating (**R6**). |
| **D6** | [`graph.py`](../atlas_core/graph.py) | Peak ~2.15 GiB RAM and ~28 min build on 85.7k passages (4 GiB laptop): `body_by_anchor` is populated across all passages and never read; `body_phrases` stays live unnecessarily; heuristic phrases are extracted for `Backup/` snapshots; cache files open once per passage (85.7k opens) and `check_source(verify=True)` re-hashes every source. | `S2` — delete dead structures, integer-intern phrases, read each `_atlas/testi/d*.txt` once per `sid`, exclude `snapshots` from heuristic `df`, bump `GRAPH_POLICY_VERSION` to `v4` (**R3**). |
| **D7** | [`index.py`](../atlas_core/index.py) | Numeric `n123-hash` references change whenever `index_source` re-indexes a modified file (`DELETE FROM nodes WHERE sid=?`), breaking naive ref-based regression tests. | `S4.3` — `evals.jsonl` / `atlas eval` uses revision-stable structural selectors (`expected_paths`, `expected_sections`, `expected_related_paths`, `expected_table`, `forbidden_paths`, `must_contain_terms`). |
| **D9** | [`client.py`](../atlas_core/client.py), [`mcp_server.py`](../atlas_core/mcp_server.py), [`memory.py`](../atlas_core/memory.py) | `SynapseClient` freezes `self.role` in `__init__` and runs `find`/`read` twice when `as_json=False`; MCP `Server` reloads `roles/*.toml` inside `cli.dispatch()` on tool calls but keeps `self.role` frozen for `allowed_tools()`, `root_guidance()`, and `synapse://notes`; `memory.related` re-hashes full source files (`verify=True`) on every call. | `S1.5` — `(mtime_ns, size)` cached `Role` reload (immutable `role_name`, never escalating `readonly -> admin`), single-pass `SynapseClient` rendering, and in-process LRU `(path, size, mtime_ns) -> sha256` cache. |
| **D12–D13** | [`view.py`](../atlas_core/view.py), [`tables.py`](../atlas_core/tables.py), [`overview.py`](../atlas_core/overview.py), [`mcp_server.py`](../atlas_core/mcp_server.py) | Round 2 A/B backlog ([AB_BENCHMARK_NOTES.md](../AB_BENCHMARK_NOTES.md)): `Backup/` ranks `#1` in `view.find()`; unbounded `table list` spikes tokens; LLMs confuse byte `--offset` with line numbers; verbose `overview <facet>` coverage header; slow scoped `census` queries. | `S1.1–S1.4` — two-phase live-then-snapshot FTS5 query (**R1**), paginated `table list`, explicit byte-cursor docs + mid-line warning, concise `overview` header + `census_scope_facet` index. |

---

## 3. Surgical Implementation Plan for `v0.6.0` (`S1` – `S5`)

### Step 1 (`S1`) — Round 2 A/B Backlog & Engine Bugfixes *(Implemented)*

- [x] **S1.1 — Snapshot demotion without FTS5 top-K regression (`index.py`, `view.py`, `tables.py`, `cli.py`) — [R1]:**
  - Added `is_snapshot INTEGER NOT NULL DEFAULT 0` to `sources` and `tables_catalog` (with in-place `v0.5` migration and safe read-only fallback on unmigrated `v0.5` indexes), plus `meta('has_snapshots')` and `sync_snapshot_flags()`.
  - Implemented two-phase live-first ranked `view.find()` (`s.is_snapshot = 0` first, backfilling `s.is_snapshot = 1` only if live headings `< limit` or `0` live conjunctive hits, never `ORDER BY s.is_snapshot` inside FTS5, and preserving full snapshot search when `scope` points into a snapshot folder; `all_matches=True` stays unranked exhaustive pagination). Applied matching live-first priority in `tables.probe()`.
- [x] **S1.2 — Compact, paginated `table list` (`tables.py`, `cli.py`, `mcp_server.py`, `client.py`):**
  - Grouped default text output by `source_path` with row/column counts and primary keys; capped inferred joins to top 12 unless `--full` / `--completo`; supported `--max-chars` (default `8000`), `--offset`, and `--scope` (`--ambito`) across CLI, MCP `table_list`, and `SynapseClient.table_list()`.
- [x] **S1.3 — Clear `read --offset` byte-cursor guardrail (`view.py`, `mcp_server.py`, `cli.py`, `workspace.py`):**
  - Clarified in MCP `read.offset`, CLI `read`/`leggi --help`, and `WORKSPACE_AGENTS` that `--offset` is a UTF-8 byte cursor copied from `continua_offset` (not a line number; use `path:LINE` for lines).
  - Snapped normal multi-line continuations to line boundaries when possible, and emitted a non-destructive warning (`offset_warning` in JSON, `Note:` in text) when a manual `--offset > 0` lands mid-line.
- [x] **S1.4 — Concise `overview <facet>` coverage + `census` covering index (`overview.py`, `index.py`):**
  - Made default coverage concise on `overview <facet>` views (full `NOT READ` / `Read with gaps` lists behind `--full` / `--completo`).
  - Added idempotent `CREATE INDEX IF NOT EXISTS census_scope_facet ON census(sid, facet, key, value)`.
- [x] **S1.5 — Safe `explicit_links` for `external` + Persistent Hot-Reload & SHA Cache (`roles.py`, `memory.py`, `client.py`, `mcp_server.py`, `common.py`, `view.py`) — [R2]:**
  - Added `[exposure].explicit_links` (`"visible_only"` default in `external` and `team`, `true` in `admin`). When `notes` do not expose the backing note, `memory.related()` exposes explicit edges **only** for confirmed structural kinds (`eccezione_deroga`, `prerequisito_vincolo`, `biforcazione_caso`, `ambito_applicazione`, `sostituzione_versione`) between visible endpoints, replacing `anchor` and `cue` with destination source heading/excerpt and setting `note_id = None`.
  - Added `(mtime_ns, size)` cached `RoleReloader` in `SynapseClient` and `mcp_server.Server` with immutable `role_name`, forbidden `readonly -> admin` escalation, and fail-closed handling on missing/corrupt TOML; removed double `find`/`read` execution when `as_json=False`; added an in-process LRU `(path, size, mtime_ns) -> sha256` cache for `memory.related()` while keeping explicit `read --verifica` uncached.

### Step 2 (`S2`) — `graph.py` RAM & I/O Cleanup (Policy `v4`) *(Implemented)*

- [x] **Remove dead structures & integer-intern phrases (`graph.py`):**
  - Deleted dead `body_by_anchor`, redundant `body_phrases`, and per-cue `sent_phrases` retention; switched passages to compact `__slots__` objects with lazy in-memory reference hashing (`ref_of`) and batched SQLite insertion.
  - Integer-interned active anchors in lexicographical order (`0..K-1`, preserving exact `v3` tie-breaking without string comparisons) with an exact 2-hash `bytearray` Bloom + anonymous compressed temp spill above `2000` live passages so `df == 1` hapax and cue-unreachable filler phrases stay out of RAM.
  - Skipped heuristic phrase extraction, `cues`, `df`/`head_df`, and `n_live` counting for `snapshots` (`Backup/`, `history/`, `tmp/`), evaluating only `may_refer` for explicit citations.
- [x] **Sequential per-source reads & opt-in `--verifica` (`graph.py`, `cli.py`, `scripts/benchmark.py`):**
  - Opened each `_atlas/testi/d*.txt` cache sequentially once per `sid` with in-memory `digest(raw) == checksum` verification (caching `may_refer` texts within a 16 MiB cap); defaulted `build_dependencies(..., verify=False)` and propagated `--verifica` / `--verify` from `update` and `graph --rebuild`.
  - Added a stdlib `ctypes` (`GetProcessMemoryInfo`) `peak_rss_mib` fallback in `scripts/benchmark.py` for Windows. Measured on a 4 GiB Windows laptop: `100`-product `peak_rss_mib` `74.2 → 44.8 MiB` (`graph_seconds` `4.85 → 2.46 s`), `1000`-product `480.1 → 108.6 MiB` (`-77.4%`, `graph_seconds` `48.42 → 28.35 s`), and full `5000`-product (`65,000` passages, `200,000` edges, `268 MiB` DB) now runs end-to-end (`331.5 MiB` total process RSS, `graph_seconds = 151.7 s`, `gold_target_in_first_6 = 1.0`, `23.4 MiB` Python heap peak at `6,500` passages).
- [x] **Policy versioning & equivalence verification — [R3]:**
  - Bumped `GRAPH_POLICY_VERSION` to `'4'`; excluded snapshots from `n_live`, `df`/`head_df`, ambiguous `by_name` / `unique_titles` / wikilink `Resolver` collisions, and reverse `snapshot -> live` reference injection while preserving explicit forward citations from snapshots.
  - Verified **100% exact edge parity** against Policy `v3` on snapshot-free corpora (`Corpus(100)` 4,000 edges + targeted tie-break/overlap/reference suite in `tests/test_v06_s2.py`, across both in-memory and Bloom-spill paths) and verified **100% live-edge invariance** when copying live files into `Backup/`.

### Step 3 (`S3`) — Section-Window FTS5, Expiring Alerts in `guides/`, & MCP `--toolset` *(Implemented)*

- [x] **S3.1 — Bounded section-window FTS5 (`index.py`, `view.py`) — [R4]:**
  - Added `section_windows(id INTEGER PRIMARY KEY, sid, section_node, lead_passage, start, end)` and FTS5 virtual table `search_sections` covering `2..4`-passage sections as 1 window and `> 4`-passage sections (including headingless files) as bounded sliding 2-passage seam windows (`[p_i, p_{i+1}]`) in O(1) streaming memory (0 rows for 1-passage sections).
  - **SQLite version compatibility (R4):** guarded `content='', contentless_delete=1` behind `sqlite3.sqlite_version_info >= (3, 43, 0)` with automatic standard-FTS5 fallback on SQLite `< 3.43`; verified incremental edit/delete lifecycle on both native SQLite `3.49.1` and simulated `< 3.43` fallback.
  - Added idempotent in-place migration (`refresh_section_windows` reading `_atlas/testi/*.txt` with zero source re-extraction) and safe read-only fallback on unmigrated `v0.5` indexes.
  - Integrated as **Tier 1.5** in `view.find()` (after single-passage `AND`, before `ANCHOR`/`OR`, preserving R1 live-first two-phase filtering and role `[visibility]`), resolving each matched window to the child passage with the most query terms (ties to `lead_passage`). Scale benchmark (`100` / `1000` products): `database_mib` unchanged (`5.5` / `53.5 MiB`), `1000`-product `index_seconds` `91.17 → 69.39 s`, `search` p50 `14.41 → 13.80 ms`, p95 `24.00 → 23.29 ms`.
- [x] **S3.2 — Expiring operational alerts inside existing guidance (`guides.py`, `roles.py`, `tables.py`, `overview.py`, `cli.py`, `client.py`) — [R5]:**
  - Extended `guide` / `guida` with `--alert` / `--avviso TEXT --expires` / `--scadenza ISO_UTC --author NAME` (rejecting `"agent"`) and `--clear-expired` / `--pulisci-scaduti`, silently filtering expired alert blocks at read time in `guides._load()` and `Role.guidance_item()`.
  - **External-role refinement (R5):** added `--for-role` / `--per-ruolo NAME` writing/clearing UTC-expiring alerts directly inside `roles/<name>.md` (picked up immediately by `Role.guidance_item()` even when `rules_file = ""` and `workspace_guides = False`), journaling `guide_alert_added` and `guide_alerts_cleared` in `events`.
  - Attached applicable `guidance` (`root` + `role` + source/scope branch, honoring `--no-guide` and `[exposure]`) to `table query`, `table count`, and `overview` (summary, facets, and lenses).
- [x] **S3.3 — MCP `--toolset` profiles (`mcp_server.py`, `client.py`, `cli.py`):**
  - Added `--toolset minimal|consult|full` (default `full`, always intersected with active `--role` permissions, never expanding) across MCP `serve` / `Server` and `SynapseClient`:
    - `minimal` (6 tools, `7,039` schema chars, `-69.6%` vs `full`): `consult`, `read`, `table_query`, `table_count`, `overview`, `flag_for_review`;
    - `consult` (9 tools, `8,796` schema chars, `-62.0%` vs `full`): adds `table_list`, `table_schema`, `explore`;
    - `full`: all tools allowed by the active role.

### Step 4 (`S4`) — Minimal `_atlas/telemetry.sqlite` (WAL), `bridge --lint`, & `atlas eval` *(Implemented)*

- [x] **S4.1 — `_atlas/telemetry.sqlite` (WAL, 3 tables) + audit filters (`telemetry.py`, `events.py`, `cli.py`, `client.py`, `mcp_server.py`) — [R6]:**
  - Replaced `.telemetry.lock` + `O(N)` JSONL rewrites with `_atlas/telemetry.sqlite` (`journal_mode=WAL`, `synchronous=NORMAL`, `busy_timeout=5000`) and 3 indexed tables (`queries`, `errors`, `review_queue`) plus `PRAGMA user_version` bit flags for one-time idempotent legacy migration from `usage.jsonl` / `review_queue.jsonl` and amortized retention pruning (`PRUNE_INTERVAL = 200`).
  - **Opt-in write discipline (R6):** `queries` writes only when `[telemetry] enabled = true`; `errors` writes only when `enabled = true` or explicit `log_errors = true` (scrubbed with `redact_text()` across CLI, MCP `Server.tool()`, and `SynapseClient.call_tool()`); opt-out and bare read-only indexes stay free of unexpected telemetry files while `flag` / `flag_for_review` remains available writing strictly to `review_queue`.
  - Added `--model` / `SYNAPSE_MODEL` (plus `model=` on `SynapseClient` and `serve --model`), recorded applied `bridges_json`, extended `flag --reason` and MCP `FLAG_REASONS` with `wrong_answer` and `escalated`, added admin-only `calibrate stats [--days 30] [--by role|model|command]`, and extended `events [--days N] [--kind KIND]` (read-only filter; hash chain and `events --verify` intact).
- [x] **S4.2 — `bridge --lint` & deterministic glossary seeding (`bridges.py`, `calibrate.py`, `cli.py`):**
  - Added `bridge --lint` / `ponte --verifica-ponti` (and integrated warnings into `calibrate inspect` / `_atlas/calibrazione.md`): warns on high-frequency single-word triggers (`df > 5%` of live passages), detects normalized phrase collisions across overlapping roles, and reports target dry-run hit counts.
  - Added `calibrate inspect --seed-glossary` / `--glossario` to deterministically extract explicit acronym definitions (`"Expanded Name (ACR)"` and `"ACR (Expanded Name)"`) from live prose caches (excluding snapshots) as `proposed`-only candidates (never auto-confirmed).
- [x] **S4.3 — Revision-stable regression runner `atlas eval` (`atlas_core/evals.py`, CLI `eval` / `collauda`, `calibrate.py`):**
  - Implemented `eval` / `collauda` running `WORKSPACE/evals.jsonl` in-process via `SynapseClient` (with `log_telemetry=False`) checking `expected_paths`, `expected_sections`, `expected_related_paths`, `expected_table`, `forbidden_paths`, and `must_contain_terms`, with `--file`, `--role`, `--fail-fast`, `--json`, and exit code `1` on failure.
  - Added `--save-eval` / `--salva-collaudo` on `calibrate approve` to append deduplicated revision-stable cases from approved proposals with verified query + target.

### Step 5 (`S5`) — `synapse-architect` Skill & Round 3 MCP A/B Benchmark *(S5.1 Implemented; S5.2 Open)*

- [x] **S5.1 — Create `examples/skills/synapse-architect/SKILL.md` & link from `AGENTS.md`:**
  - Authored the portable 4-phase pre-production companion to `examples/skills/synapse-calibrate/SKILL.md` enforcing `untrusted_source_text`, named human `--author` (never `agent`), and strict `[visibility]` boundaries:
    - Phase 1: `atlas.toml` hygiene (`doctor --source`, `profile`, `prefer_text_twins`, `excludes`, `snapshot_folders`, `[tabular]`, `[telemetry]`).
    - Phase 2: corpus-driven draft of `RULES.md`, `roles/*.toml` + `roles/<name>.md` (`role preview`), and `guides/**/GUIDE.md` + expiring `--alert --expires [--for-role NAME]`.
    - Phase 3: controlled seed (`calibrate inspect --seed-glossary`, `bridge --lint`, confirmed structural `link`s for `explicit_links`).
    - Phase 4: pre-go-live `atlas eval` sign-off (10–15 revision-stable cases including adversarial `forbidden_paths` role-leak checks), `--toolset minimal|consult|full` MCP / `SynapseClient` handover, and `events --verify`.
  - Linked `synapse-architect` concisely from [AGENTS.md](../AGENTS.md) Step 4 and Step 8 while keeping solo onboarding fast, and added verification in `tests/test_v06_s5.py`.
- [ ] **S5.2 — Release gates & Round 3 MCP A/B measurement *(Open)*:**
  - Run `python pack.py`, `python -m unittest discover -v`, `python scripts/evaluate_demo.py`, `python scripts/audit_public.py`, and `python scripts/benchmark.py scale` (before/after `S2` and `S3`).
  - Run Round 3 A/B on the 5,595-source test corpus via `python atlas.py serve --toolset consult` and record latency, token overhead, and precision in [AB_BENCHMARK_NOTES.md](../AB_BENCHMARK_NOTES.md).

---

## 4. Open Questions & Verification Gate

- **Empirical gate before `v0.7+`:** Round 3 MCP A/B (`S5`) has not been run yet; latency, context overhead of `--toolset consult`, and residual recall gaps after `search_sections` + `bridges` remain **open measurements**.
- **SQLite `< 3.43` fallback path (`R4`):** verified in `tests/test_v06_s3.py` via simulated `< 3.43` fallback flag (clean incremental edit/delete without `OperationalError`); native CI run on an older SQLite binary remains optional.
- **Single-pass vs two-phase `view.find()` latency (`R1`):** benchmark both snapshot-free and snapshot-heavy corpora in `scripts/benchmark.py scale`.

---

## 5. Evidence-Gated Reserve for `v0.7+` (Do Not Build Yet)

Only activate after `v0.6.0` Round 3 MCP measurements justify the complexity:

1. **Hash-anchored `section_enrichments`:** only if `search_sections` + `bridges` still leave significant paraphrase recall gaps. Must live in `_atlas/enrichments.json` keyed by `section_sha256`, generated strictly per single file (no cross-file context to prevent blind-oracle role leaks), invalidated to `stale` on any byte change (Contract Rule 6), and labelled `[via: section_enrichment]`.
2. **Incremental delta-graph:** only if cleaned `S2` `graph.py` still takes `> 15–20 s` on target corpora (`> 250k` passages). Must recompute `dirty_src_nodes` including sources whose outgoing edges pointed to modified/removed files (preserving `max_out_per_node = 5` promotion) and `unique_titles` collisions.
3. **Optional `candidate_provider` Python hook on `SynapseClient`:** only if a host backend needs external dense retrieval/reranking — pass pre-filtered `vis_sids` into `Callable[[str, set[int], int], list[tuple[int, float]]]` and merge downstream of exact conjunctive matches (`[via: external_proposer]`), keeping `atlas_core` 100% stdlib and zero-network.
