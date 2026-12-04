# Changelog

## Unreleased

Latency, token and answer-style fixes found by an A/B comparison of a harness
consulting a large private workspace against the same harness on the raw
filesystem:

- **`consult` budget and single reading:** each selected passage is read once;
  `--max-chars` now bounds the whole text or JSON result, including guidance,
  related evidence and tabular matches. When evidence does not fit, `partial`
  says so; a shortened passage keeps its exact normalized byte range, `offset`
  and `continua_offset` within the same read window (`--neighbors 1` when it was
  read with neighbours). The hard-coded "cite the reference and path" sentence
  is gone: `RULES.md` and the active role's guidance set the citation style, and
  MCP `initialize` / `SynapseClient.system_guidance()` include `RULES.md`
  (owner sessions) or the role's voice and rules file (role sessions).
- **Tabular probe speed and precision:** `tables.sqlite` gains `table_vocab`, a
  term -> table pre-index read from the FTS5 indexes (built on ingestion; an
  older index is migrated by the next `update`), so the consult probe opens only
  the tables that can match instead of all of them. The fallback for mixed
  prose+table questions needs two specific words of the question in the same
  row, ranked by BM25: words used by over 1% of the collection's passages (at
  least 50) are its everyday vocabulary and never count, and accents fold as in
  FTS5. Single-word matches are no longer offered as hints.
- **Snapshot copies in the graph:** sources inside `backup`, `history` or `tmp`
  folders keep their explicit links, but no lexical candidate is proposed to or
  from them, so dated copies no longer fill the related evidence of the live
  document. `snapshot_folders` in `atlas.toml` changes the names (`[]` turns it
  off); the policy is recorded with the graph and a change rebuilds it.
- **Fast `overview`:** root census aggregates are materialized by `update`; the
  compact JSON returns exact totals in `completeness.path_counts`, `table_count`
  and `twin_count` with short previews, and `--full` / `--completo` (MCP `full`)
  returns every path, table and twin pair exactly as before.
- **Optional Obsidian export:** vault note names stay under the Windows path
  limit (hashed when needed, reserved device names escaped), and a file-system
  error in the vault is reported in `visuals.obsidian_error` instead of failing
  `update`.
- **Navigation without the shell:** folder pages in `explore` list real
  sub-folders and documents through presentation groups; `explore --json` pages
  with `continua_offset` (6000 characters by default, text pages stay at 1600);
  `explore` is available in `SynapseClient` and as an MCP
  tool; the workspace `AGENTS.md` template points to `serve` and to the
  workspace tools instead of the source tree, and asks for one `read` call with
  several references instead of one call per file. `include_agents_md = true` opts in
  to indexing project `AGENTS.md` files. `SynapseClient.call_tool('overview')`
  forwards every switch (`orphans`, `broken`, `to`, `from`, …).

`v0.6.0` Step 1 (`S1.1`–`S1.5`) — Round 2 A/B backlog & engine fixes (see [docs/DESIGN_V06.md](docs/DESIGN_V06.md)):

- **Snapshot demotion without FTS5 top-K regression (`S1.1` / R1):** added
  `is_snapshot` to `sources` (`atlas.sqlite`) and `tables_catalog`
  (`tables.sqlite`), plus `meta('has_snapshots')`, migrated in-place by
  `update` without re-extracting sources (with safe read-only fallback on
  unmigrated `v0.5` indexes). Ranked `view.find()` runs a two-phase live-first
  query (`s.is_snapshot = 0`, backfilling `s.is_snapshot = 1` only when needed)
  without sorting on `s.is_snapshot` inside FTS5 and without filtering snapshots
  when `--scope` points into a snapshot folder; `tables.probe()` applies
  matching live-first priority.
- **Compact, paginated `table list` (`S1.2`):** grouped default text output by
  `source_path` with row/column counts and primary keys, capped inferred
  candidate joins to the top 12 unless `--full` / `--completo` is passed, and
  added `--max-chars` (default `8000`), `--offset`, and `--scope` (`--ambito`)
  across CLI, MCP `table_list`, and `SynapseClient.table_list()`.
- **Byte-cursor guardrail on `read --offset` (`S1.3`):** clarified in MCP
  `read.offset`, CLI `read`/`leggi --help`, and workspace `AGENTS.md` that
  `--offset` is a UTF-8 byte cursor copied from `continua_offset` (not a line
  number — use `path:LINE` for lines). Normal multi-line continuations snap to
  line boundaries when possible, and `view.read()` emits a non-destructive
  warning (`offset_warning` in JSON, `Note:` in text) when a manual
  `--offset > 0` lands mid-line.
- **Concise `overview <facet>` coverage & `census_scope_facet` index (`S1.4`):**
  facet views now print concise count-only coverage statements by default (full
  `NOT READ` / `Read with gaps` path lists behind `--full` / `--completo`), and
  `atlas.sqlite` gains an idempotent covering index
  `census_scope_facet ON census(sid, facet, key, value)`.
- **Safe `explicit_links` (`R2`), `Role` hot-reload, single-pass `SynapseClient`,
  and SHA-256 LRU cache (`S1.5`):** added `[exposure].explicit_links` (default
  `"visible_only"` on `external` and `team`, `true` on `admin`). When `notes`
  are hidden, `memory.related()` exposes explicit links only for confirmed
  structural kinds (`eccezione_deroga`, `prerequisito_vincolo`,
  `biforcazione_caso`, `ambito_applicazione`, `sostituzione_versione`) between
  visible endpoints, replacing `anchor` and `cue` with destination source
  heading/excerpt and setting `note_id = null`. Added `(mtime_ns, size)` cached
  `Role` hot-reload (`RoleReloader`) in `SynapseClient` and `mcp_server.Server`
  with immutable `role_name`, forbidden `readonly -> admin` escalation, and
  fail-closed handling on missing/corrupt TOML; eliminated double `find`/`read`
  calls when `as_json=False`; added an in-process LRU SHA-256 cache for
  `memory.related()` while keeping explicit `read --verifica` uncached.

`v0.6.0` Step 2 (`S2`) — `graph.py` RAM & I/O cleanup and Policy `v4` (see [docs/DESIGN_V06.md](docs/DESIGN_V06.md)):

- **Memory & I/O slimming (`atlas_core/graph.py`, `atlas_core/cli.py`):**
  deleted dead `body_by_anchor` and redundant `body_phrases` / `sent_phrases`
  retention; switched passages to compact `__slots__` objects with lazy
  in-memory reference hashing; integer-interned active anchors in
  lexicographical order (preserving exact `v3` tie-breaking) with an exact
  Bloom-backed anonymous spill above `2000` live passages so `df == 1` hapax
  and cue-unreachable filler phrases stay out of RAM; opened each
  `_atlas/testi/d*.txt` cache sequentially once per `sid` with in-memory
  checksum verification; defaulted `build_dependencies(..., verify=False)` and
  propagated `--verifica` / `--verify` from `update` and `graph --rebuild`.
- **Snapshot-invariant Policy `v4` (`R3`):** bumped `GRAPH_POLICY_VERSION` to
  `'4'`; excluded snapshot folders from heuristic phrase extraction, `df` /
  `head_df`, live `n_passages`, and ambiguous `by_name` / `unique_titles` /
  wikilink collisions, and suppressed reverse `snapshot -> live` reference
  injection while keeping explicit forward citations from snapshots. Adding
  copies inside `Backup/` leaves every live edge invariant, while snapshot-free
  corpora match Policy `v3` edge-for-edge (verified on `Corpus(100)` — 4,000
  edges — and targeted tie-break tests).
- **Scale benchmark & Windows RSS telemetry (`scripts/benchmark.py`):** added a
  stdlib `ctypes` (`GetProcessMemoryInfo`) `peak_rss_mib` fallback on Windows.
  On a 4 GiB Windows laptop, `1000`-product (`13,000` passages) peak RSS
  dropped from `480.1 MiB` to `108.6 MiB` (`-77.4%`, `graph_seconds` `48.42 s`
  → `28.35 s`), and the full `5000`-product (`65,000` passages, `200,000`
  edges) scale tier now runs end-to-end (`331.5 MiB` total process RSS,
  `graph_seconds = 151.7 s`, `gold_target_in_first_6 = 1.0`).

`v0.6.0` Step 3 (`S3.1`–`S3.3`) — Section-window FTS5, expiring operational alerts, & MCP `--toolset` (see [docs/DESIGN_V06.md](docs/DESIGN_V06.md)):

- **Bounded section-window FTS5 (`S3.1` / R4 — `atlas_core/index.py`, `atlas_core/view.py`):**
  added `section_windows(id, sid, section_node, lead_passage, start, end)` and
  FTS5 virtual table `search_sections` indexing `2..4`-passage sections as one
  window and `> 4`-passage sections (including headingless files) as bounded
  sliding 2-passage seam windows (`[p_i, p_{i+1}]`) in O(1) streaming memory
  (1-passage sections add 0 rows). Guarded `content='', contentless_delete=1`
  strictly behind `sqlite3.sqlite_version_info >= (3, 43, 0)` with clean
  standard-FTS5 fallback on SQLite `< 3.43` so incremental `DELETE` never fails.
  Added idempotent in-place migration (`refresh_section_windows`, reading
  cached `_atlas/testi/*.txt` with zero source re-extraction) and read-only
  fallback on unmigrated `v0.5` indexes. Integrated `search_sections` as
  **Tier 1.5** in `view.find()` (after single-passage `AND`, before
  `ANCHOR`/`OR`, preserving R1 live-first two-phase filtering and role
  `[visibility]`), resolving each matched window to the child passage with the
  most query terms (breaking ties to `lead_passage`). Scale benchmark (`100` /
  `1000` products) confirmed zero DB bloat (`5.5` / `53.5 MiB`) and zero search
  latency regression (`1000`-product `search` p50 `14.41 → 13.80 ms`, p95
  `24.00 → 23.29 ms`).
- **Expiring operational alerts (`S3.2` / R5 — `atlas_core/guides.py`, `atlas_core/roles.py`, `atlas_core/tables.py`, `atlas_core/overview.py`, `atlas_core/cli.py`, `atlas_core/client.py`):**
  extended `guide` / `guida` with `--alert` / `--avviso TEXT`,
  `--expires` / `--scadenza ISO_UTC`, `--for-role` / `--per-ruolo NAME`, and
  `--clear-expired` / `--pulisci-scaduti` (rejecting `--author agent` and
  recording `guide_alert_added` / `guide_alerts_cleared` events). Expired alert
  blocks are silently filtered at read time in both `guides._load()` and
  `Role.guidance_item()`. `--for-role NAME` writes/clears expiring UTC alerts
  directly inside `roles/<name>.md` (read fresh on every turn even when
  `rules_file` is empty and `workspace_guides = False` on `external` roles).
  Attached applicable `guidance` (`root` + `role` + source/scope branch,
  honoring `[exposure]` and `--no-guide`) to `table query`, `table count`, and
  `overview` (summary, facets, and lenses; static `_atlas/panorama.md` export
  passes `guide=False`).
- **Bounded MCP & `SynapseClient` `--toolset` profiles (`S3.3` — `atlas_core/mcp_server.py`, `atlas_core/client.py`, `atlas_core/cli.py`):**
  added `--toolset minimal|consult|full` (default `full`, always intersected
  with active `--role` permissions, never expanding): `minimal` exposes 6 tools
  (`consult`, `read`, `table_query`, `table_count`, `overview`,
  `flag_for_review`; `-69.6%` schema bytes vs `full`), `consult` exposes 9 tools
  (adding `table_list`, `table_schema`, `explore`; `-62.0%`), and `full`
  exposes all tools allowed by the active role.

`v0.6.0` Step 4 (`S4.1`–`S4.3`) — Minimal WAL `_atlas/telemetry.sqlite`, `bridge --lint`, glossary seeding, & `atlas eval` (see [docs/DESIGN_V06.md](docs/DESIGN_V06.md)):

- **WAL `_atlas/telemetry.sqlite` & audit filters (`S4.1` / R6 — `atlas_core/telemetry.py`, `atlas_core/events.py`, `atlas_core/cli.py`, `atlas_core/client.py`, `atlas_core/mcp_server.py`):**
  replaced `.telemetry.lock` and `O(N)` full-file JSONL rewrites with a 3-table
  WAL SQLite store (`queries`, `errors`, `review_queue`; `journal_mode=WAL`,
  `synchronous=NORMAL`, `busy_timeout=5000`, indexed on `ts`, `role`,
  `session_id`) with amortized retention pruning (`PRUNE_INTERVAL = 200`) and
  one-time idempotent auto-migration from legacy `usage.jsonl` /
  `review_queue.jsonl`. Enforced strict opt-in write discipline (**R6**):
  `queries` writes only when `[telemetry] enabled = true`, `errors` writes only
  when `enabled = true` or `log_errors = true`, and opt-out / bare read-only
  indexes create zero telemetry files (`flag` / `flag_for_review` remains
  available writing strictly to inert `review_queue`). Added `--model` /
  `SYNAPSE_MODEL` (plus `model=` on `SynapseClient` and `serve --model`),
  recorded applied `bridges_json` and PII-redacted errors across CLI, MCP
  `Server.tool()`, and `SynapseClient.call_tool()`, extended `flag --reason`
  and MCP `FLAG_REASONS` with `wrong_answer` and `escalated`, added admin-only
  `calibrate stats [--days 30] [--by role|model|command]`, and added read-only
  `events [--days N] [--kind KIND]` filters (preserving the unbroken hash chain
  and `events --verify`).
- **`bridge --lint` & `--seed-glossary` (`S4.2` — `atlas_core/bridges.py`, `atlas_core/calibrate.py`, `atlas_core/cli.py`):**
  added `bridge --lint` / `ponte --verifica-ponti` (and integrated its warnings
  into `calibrate inspect` and `_atlas/calibrazione.md`), warning on
  high-frequency single-word triggers (`df > 5%` of live passages), detecting
  normalized phrase collisions across overlapping roles, and reporting target
  dry-run hits. Added `calibrate inspect --seed-glossary` / `--glossario` to
  deterministically extract explicit acronym definitions (`"Expanded Name (ACR)"`
  and `"ACR (Expanded Name)"`) from live prose as `proposed`-only candidates
  (never auto-confirmed).
- **Revision-stable regression runner `atlas eval` & `--save-eval` (`S4.3` — `atlas_core/evals.py`, `atlas_core/calibrate.py`, `atlas_core/cli.py`):**
  added `eval` / `collauda` running `WORKSPACE/evals.jsonl` in-process via
  `SynapseClient` against structural selectors that survive node ID renumbering
  (`expected_paths`, `expected_sections`, `expected_related_paths`,
  `expected_table`, `forbidden_paths`, `must_contain_terms`) with `--file`,
  `--role`, `--fail-fast`, `--json`, and non-zero exit code (`1`) on any failed
  case. Added `calibrate approve --save-eval` / `--salva-collaudo` to append
  deduplicated revision-stable checks from approved proposals with verified
  query + target.

`v0.6.0` Step 5 (`S5.1`) — Portable `synapse-architect` pre-production skill (see [docs/DESIGN_V06.md](docs/DESIGN_V06.md); `S5.2` Round 3 MCP A/B open):

- **Pre-production architecture skill (`examples/skills/synapse-architect/SKILL.md`, `AGENTS.md`, `tests/test_v06_s5.py`):**
  shipped the portable 4-phase pre-go-live workflow covering `atlas.toml`
  hygiene (`doctor --source`, `profile`, `prefer_text_twins`, `excludes`,
  `snapshot_folders`, `[tabular]`, `[telemetry]`), data-driven governance
  drafting (`RULES.md`, `roles/*.toml` + `role preview`, `guides/**/GUIDE.md`,
  and expiring `--alert --expires [--for-role NAME]` notices while keeping
  source text and `candidate_notices` strictly `untrusted_source_text`),
  controlled seeding (`calibrate inspect --seed-glossary`, `bridge --lint`, and
  confirmed structural `link`s), and revision-stable `atlas eval` sign-off
  (including adversarial `forbidden_paths` checks) plus `--toolset` MCP /
  `SynapseClient` handover and `events --verify`. Linked concisely from
  [AGENTS.md](AGENTS.md) Step 4 and Step 8 while keeping solo onboarding fast.
- **Portable cross-PC launcher, auto-compaction, & onboarding docs (`atlas_core/workspace.py`, `atlas_core/index.py`, `atlas_core/tables.py`, `docs/ONBOARDING.md`, `AGENTS.md`):**
  workspace `atlas.py` launchers check `SYNAPSE_KB_DIR` (directory or direct
  `atlas.py` / `atlas.pyz` path) before falling back to the init-time engine
  path; `index.py` and `tables.py` automatically optimize/vacuum deleted FTS5
  tombstones and large dead freelist pages on `update`; and onboarding/CLI
  guides document autonomous `source = "documents"` workspaces, `SYNAPSE_KB_DIR`
  resolution, and `dist/atlas.pyz` usage across machines.
- **Natural-language & spoken-query recall hardening (`atlas_core/common.py`, `atlas_core/view.py`):**
  added a decoupled `QUERY_STOP` set (Italian/English conversational possessives
  and modals stripped only in `query_words()` with accent folding, leaving
  `STOP`/`DOMAIN_GENERIC` and graph Policy v4 invariant) and upgraded Tier
  `ANCHOR` to union up to 3 rarest selective anchors and rescore the bounded
  candidate set with unbiased single-occurrence FTS5 `bm25()`, preventing a
  single low-DF off-vocabulary word from hijacking multi-term queries while
  preserving two-phase `is_snapshot` demotion (R1) and role `[visibility]`.

## 0.5.0 — 2026-11-26

Complete multi-structure, multi-role, and offline-calibrated release implementing
[docs/DESIGN_V05.md](docs/DESIGN_V05.md) across three phases plus low-latency
in-process SDK and comparative benchmark:

- **Phase 1 — Streaming tabular engine, document hygiene & filter honesty:**
  - Dedicated `_atlas/tables.sqlite` ingestor (`atlas_core/tables.py`) for large
    `.csv`, `.tsv` and `.xlsx` files (`>= 200` rows or `>= 512 KiB`, plus
    relational sibling tables) with verbatim raw cell text, validated numeric
    and ISO-date shadow columns, Excel serial-date & spilled shared-strings
    streaming, filter-aware FTS5/B-tree query planning, inferred candidate joins,
    and content-addressed row anchors (`table:NAME#KEY=VAL`).
  - Bilingual `table`/`tabella` CLI (`list`, `schema`, `query`, `count`) and MCP
    tools (`table_list`, `table_schema`, `table_query`, `table_count`), plus
    federated `consult` probes (including compact filterable column hints) and
    `overview` table summaries.
  - Stratified PDF/text cross-format twin detection (`prefer_text_twins`),
    conservative heuristic `.txt` headings (`origin = euristica`) layered over
    bounded passages, and non-executing inline `candidate_notice` detection.
  - Universal `outside_filter` check ("0 conjunctive in filter -> N elsewhere
    allowed") across scoped prose search and filtered tabular queries/counts.
- **Phase 2 — Consultation roles, zero-leak isolation & CTO governance console:**
  - Optional `WORKSPACE/roles/<name>.toml` policies (`external`, `team`, `admin`
    presets) enforcing `readonly` mutation blocking, POSIX `[visibility]` globs,
    `[exposure]` (`notes`, `precedents`, `readings`, `workspace_guides`,
    `allow_guides`, `events`), and role voice/rules (`role`/`ruolo` CLI +
    `role preview` + immutable `serve --role NAME` MCP binding).
  - Zero side-channel leakage across `dependencies`, `memory.related`, `census`,
    `completeness`, `tables`, MCP `tools`/`resources`, and uniform `Not found`
    errors.
  - Offline governance & knowledge-graph console (`viewer.html`, schema
    `synapse-kb-graph-2`) with Overview & Coverage, interactive 1-hop/2-hop
    Ego-Graph Explorer, deterministic PageRank hubs/clusters, Tabular Catalog,
    Role Security switcher, Obsidian `Tables/` notes, and physically filtered
    `export --role NAME --output DIR`.
  - Adaptive 1-fork `doctor --workspace` discovery and `doctor --source PATH`
    pre-flight PDF check (`pypdf_install_needed`).
- **Phase 3 — Lexical bridges, redacted telemetry, review queue & `calibrate`:**
  - `atlas_core/bridges.py`: `bridges` + `bridges_fts` in `atlas.sqlite` backed
    up to `_atlas/bridges.json` (`uid` content-addressed, monotone `revoked`),
    supporting `terms`, `path`, `section`, and `table_filter` targets, whole-
    expression role-visible matching tagged `via: bridge #<id>` without starving
    exact conjunctive matches, and structural target tracking across `update`.
  - `atlas_core/telemetry.py`: opt-in `_atlas/usage.jsonl` (`[telemetry]` in
    `atlas.toml`, bounded by entries/days/MiB) with deterministic PII & high-
    cardinality key scrubbing, plus strictly inert `_atlas/review_queue.jsonl`
    written under `.telemetry.lock` from mechanical friction, rate-limited
    `flag_for_review` (`readonly` tagged `trust = "untrusted_external"`,
    working even when telemetry is off), and manual `flag`/`segnala`.
  - `atlas_core/calibrate.py`: deterministic `calibrate inspect` (and
    `--since-update`) writing `_atlas/calibrazione.md`, human-approved
    `calibrate approve` / `reject` / `apply` enforcing named `--author` (never
    `"agent"`) on `guides/`, `roles/`, `RULES.md`, and confirmed bridges,
    bilingual CLI + MCP parity, and portable skill at
    `examples/skills/synapse-calibrate/SKILL.md`.
- **Format coverage & pre-flight setup:**
  - Pure-stdlib `.rtf` extractor (strips font/style/image groups, decodes
    Windows-1252 hex and Unicode escapes) and `.eml` MIME email extractor
    (extracts headers, plain/cleaned-HTML body, lists attachments by name
    without indexing raw Base64 blobs).
  - Optional legacy `.xls` support via `xlrd` (`pip install ".[xls]"`),
    supporting both prose row blocks and `_atlas/tables.sqlite` streaming,
    auto-detected alongside `.pdf` by `doctor --source PATH`.
- **In-process Python SDK & reproducible RAG benchmark:**
  - `atlas_core/client.py` (`SynapseClient`) for low-latency custom agent and
    voice (`STT -> LLM -> TTS`) harnesses with immutable role binding and
    `tools_schema()` / `call_tool()`.
  - `scripts/benchmark_rag.py` comparing Synapse KB v0.5 against a flat-chunk
    cosine RAG baseline across five domain-agnostic tasks.

## 0.4.0a1 — prepared 2026-11-15, not yet published

Questions about the whole collection ("how many", "which ones", "all those
that", "when", "what is missing") get an answer that is a count of rows, each
row readable in its source, together with what the count was made on. See
[docs/OVERVIEW.md](docs/OVERVIEW.md).

- Census, built with the index: every front-matter field, `[[wikilink]]`,
  Markdown link, web address, written date, capitalised name and relation cue,
  with the byte range and hash of the characters that state it.
- `overview` (`panorama`): the map of the collection; `overview FACET [KEY
  [VALUE]]` lists what is behind a count; `--orphans`, `--broken`, `--to`,
  `--from` for links. Every answer starts with a completeness block: sources
  read, not extracted, read with gaps, changed since the index.
- `consult` opens with a VIEW FROM ABOVE block when the question is about the
  whole and the census or a lens holds what it names; the passages below it
  are then labelled as examples.
- `study` (`studia`): reading under a lens. The engine serves unread passages
  in order, refuses a recording in which a quote is not in its passage, and
  keeps a ledger of what was read by path and text hash. Facts are attributed,
  proposed, revocable; they leave the counts when their words leave the source.
- `overview LENS [KIND]`, `--by ATTRIBUTE`, `--timeline`, `--all`: inventories
  of recorded facts, with how much of the lens scope was read.
- `insight` (`sintesi`): a conclusion that cites facts. Refused without enough
  distinct passages and a statement of how the contrary was looked for. Shown
  with its reader, date, coverage, contrary facts and the owner's answer;
  marked NO LONGER CURRENT when evidence or coverage got worse.
- Wikilinks are references for the graph: on a 55-source wiki, 551 reference
  edges instead of 19.
- `_atlas/panorama.md` (the map), `_atlas/letture.md` and `letture.json`
  (readings and insights) are written as generated views.
- MCP: `overview`, `study`, `define_lens`, `record_reading`, `insights`,
  `add_insight`, `answer_insight`, `revoke_facts`.
- Fixed: an MCP subscriber could miss a change made right after subscribing
  (the watcher read its starting point after the change).
- Fixed: `dist/SHA256SUMS` built on Windows had CRLF line endings, so
  `sha256sum -c` failed on Linux and macOS. `pack.py` and
  `scripts/package_public.py` now write LF.
- Sample lenses in `examples/lenses/`.

- A quote counts as `exact` only while the recorded bytes of the indexed text
  still hold its words; the same file hash alone is not trusted.
- `_atlas/letture.md` and `letture.json` are regenerated at every `update`, so
  coverage and the state of each quote follow the sources.

The first `update` with 0.4 re-indexes every source, which builds the census.
Notes follow their passages as before. Workspaces made earlier keep their old
AGENTS.md, which does not mention `overview`, `study` or `insight`; copy it
from a new workspace created with `init`.

## 0.3.0a1 — prepared 2026-11-10, not yet published

- `consult "question"`: searches, reads the best matches as whole sections
  where they fit, and returns guidance and related evidence in the same call.
- Guidance per folder or document (`guide`), stored in `WORKSPACE/guides/`,
  returned by consult, search, read and explore from the root down; changes
  are recorded in the event journal. `--no-guide` omits it.
- `read --section`; absolute paths of original files are accepted wherever a
  reference is; `--scope`, `--neighbors`, `--all` as English option names.
- `doctor --workspace PATH` lists setup progress and the next step.
- The workspace launcher works from any directory.
- Repository and workspace AGENTS.md rewritten: step-by-step installation from
  a link, and consulting through one command.
- MCP: `consult` and `guide` tools; the root guide is part of the server
  instructions.
- The HTML graph is drawn on a canvas with a layout that stops when done.
  On a 55-source, 3,850-passage test corpus the page needed 0.24 s of browser
  main-thread time instead of 4.1 s.

The first `update` with 0.3 re-indexes every source. Workspaces made earlier
keep their old launcher and AGENTS.md; to refresh them, copy both from a new
workspace created with `init`.

## 0.2.0a1 — prepared 2026-11-09, not yet published

- Note bindings store the annotated text. After a source changes a binding is
  `exact`, `relocated` (identical text, same file and heading path: automatic),
  `drifted` (flagged proposal; `notes --rebind ID --author NAME`) or `stale`.
  `notes --review` lists what needs a person.
- Dependency candidates carry a typed relation, an origin and the byte range
  and hash of the cue sentence. New relations: scope, supersedes. New origin
  `reference`: Markdown links, cited file names and uniquely titled headings.
- Hash-chained event journal (`events`, `events --verify`).
- Readers no longer take the operation lock (SQLite WAL); writers queue.
- `notes --import` merges another workspace's `memory.json` by content address.
- MCP stdio server: `serve`, with resource subscriptions.
- Search accepts inflected forms as a labelled tier before partial matches.
- DOCX table rows are kept on one line.
- Saving a note no longer scans the corpus.
- `scripts/benchmark.py`; results in docs/EVOLUTION.md.
- Obsidian vault mirrors the source folders: readable file names, one hub note
  per document, folder tags, and graph colours per folder unless the vault
  already has its own graph settings. Files from the earlier flat layout
  (`section-….md`) are removed on the next export; notes you added stay.
- HTML graph: folders and documents are nodes, colours and a legend follow the
  source folder, relationships are drawn clearly, the view fits the window,
  and "Only linked" hides everything without a relationship.

Changed behaviour: a note on an untouched passage of an edited file stays
bound (0.1 marked it stale). `memory.json` uses `synapse-kb-memory-2`. The
first `update` with 0.2 re-indexes every source.

## 0.1.0a1 — prepared 2026-11-09, not yet published

- Agent-guided onboarding, separate workspaces, external sources and local rules.
- Atlas structural extraction, source verification, FTS5 search and bounded reads.
- Ordinary source modules for graph generation; no runtime patching.
- Shared observations with attribution, proposed/confirmed state, expiry and revocation.
- Persistent manual links, exact-revision rebinding and stale-binding review data.
- Related evidence prepended in text and included in JSON.
- Generic offline HTML/Obsidian exports with explicit selection bounds.
- Synthetic demo, regression suite, portable build, package configuration and CI.

The public alpha has no inherited release history. Earlier private experiments
are not public accuracy or performance benchmarks.
