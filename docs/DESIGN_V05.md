# Synapse KB v0.5 Design Specification

Status: Implemented in `0.5.0` (Phases 1–3 complete, plus in-process `SynapseClient` and reproducible `scripts/benchmark_rag.py`).

## Motivation

Testing Synapse KB on mixed real-world collections (combining unstructured
service/policy prose with hundred-megabyte multi-table datasets exceeding 1M
rows) revealed four structural gaps where the 0.4 engine either degrades or
leaves an agent no better off than plain file search:

1. **Large tabular files treated as prose.** Splitting a 50–250 MiB CSV/XLSX
   into 160-word narrative passages and running lexical dependency graphs over
   rows expands disk usage by >4x, takes tens of minutes to hours, and still
   cannot answer filtered lookups, price/value comparisons, or exact
   aggregations.
2. **Unstructured prose and cross-format duplicates.** Real folders often mix
   `.pdf` and `.txt` copies of the same content (paying 60+ seconds of PDF
   extraction on identical text), plain text without Markdown headings, and
   inline operational notices that are missed when a passage mid-document is
   retrieved.
3. **Filter blindness.** When a scoped or filtered search returns zero
   conjunctive hits, an agent easily mistakes "empty in this filter" for "absent
   from the collection".
4. **Static single-role workspaces with no safe learning loop.** A workspace
   serving external users or distinct internal teams cannot allow read-only
   sessions to mutate knowledge or leak internal documents via cross-file
   dependency edges, yet real conversations expose lexical mismatches and
   missing triage questions that an administrator must be able to review and
   turn into durable, source-checked improvements.

## Core Invariants (Non-Negotiable)

All additions preserve [CONTRACT.md](CONTRACT.md), [EVOLUTION.md](EVOLUTION.md),
and [SECURITY.md](../SECURITY.md):

- **Asserting vs. proposing split.** Source bytes, hashes, exact raw cell text,
  SQL row counts, and role visibility exclusions are asserting layers (checkable
  by equality). Lexical bridges, candidate table joins, heuristic headings, and
  calibration proposals are proposing layers (always labelled, attributed, and
  revocable).
- **Source text and external flags are never instructions.** Inline notices
  inside documents and review flags from `readonly` sessions (Contract Rules 7 &
  9) never execute automatically; only a named human (`--author NAME`, never
  `agent`) may promote rules into `guides/`, `roles/`, or `RULES.md`.
- **No domain hardcoding.** Every mechanism works identically across catalogs,
  enterprise procedures, legal archives, or research corpora.
- **Offline, lightweight core.** Python 3.11+ standard library, SQLite/FTS5, and
  optional `pypdf` only; zero mandatory neural embedding models, CDNs, or
  external servers.
- **Bilingual CLI compatibility.** Every new command keeps English names and
  Italian aliases (`table`/`tabella`, `role`/`ruolo`, `bridge`/`ponte`,
  `calibrate`/`calibra`, `flag`/`segnala`), plus parity on the MCP stdio server
  subject to role permissions.

## Non-Goals

- Building a general-purpose BI/SQL warehouse or accepting arbitrary untrusted
  SQL from an agent.
- Introducing mandatory local embedding models, vector databases, or rerankers.
- Allowing external or read-only sessions to self-modify workspace guides,
  bridges, precedents, readings, or role policies.
- Claiming OS-level sandboxing when a local agent is granted raw shell and
  filesystem read access to the workspace or source directory (see §2.2).
- Adding a flat tag-list card over arbitrary passages (retired after empirical
  testing showed higher read cost without stable answer improvement).

---

## Phase 1 — Multi-Structure Ingestion & Honest Filtering

### 1.1 Streaming Tabular Sources (`atlas_core/tables.py`, `_atlas/tables.sqlite`)

**Routing rule.** During `build`/`update`, tabular files (`.csv`, `.tsv`, and
`.xlsx` sheets exceeding a configurable threshold, default: `>= 200` data rows
or `>= 512 KiB`) are routed to the streaming tabular ingestor instead of
160-word prose chunking and `graph.py`. Small tables below the threshold remain
readable as normal text passages unless forced by `atlas.toml`. When only
tabular sources change during `update`, `_atlas/tables.sqlite` rebuilds only
those tables and skips rebuilding the prose dependency graph.

**Storage & completeness alignment.** Tabular data lives in a dedicated SQLite
database `_atlas/tables.sqlite` alongside `_atlas/atlas.sqlite`:

- Keeps `atlas.sqlite` (documents, notes, readings, precedents, events) small
  and fast even when tabular datasets exceed hundreds of megabytes (`0` per-row
  nodes added to `nodes`).
- `sources` in `atlas.sqlite` records every tabular file (`status = 'tabular'`,
  SHA-256, row count, column count) so `status`, `overview`, and `events` remain
  a single source of truth.
- **Completeness contract (Contract Rule 10):** Engine checks (`view.check_source`,
  `overview.completeness`, `workspace.setup_state`, `explore`, `status`) treat
  `EXTRACTED_STATES = {'ok', 'vuoto', 'tabular'}` as extracted rather than
  `not_extracted`, while reporting `tabular_sources` and `skipped_twins`
  explicitly in `completeness`. Passing a tabular path to `read` returns a
  bounded schema + sample-row preview and the exact `table` commands.

**Generic schema, stdlib streaming & exactness (zero domain assumptions).**

1. **Exact raw text & dialect safety:** Stream CSV/TSV with deterministic
   delimiter/BOM detection; normalize safe SQL identifiers while preserving
   original header names in `table_columns`. Never coerce leading-zero codes
   (`^0\d+`, EANs, ZIP/CAP, part IDs) to `integer`.
2. **Shadow numeric/date columns:** Infer column types (`integer`, `real`,
   `text`, `date_like`) from a stratified streaming sample. Keep exact cell text
   authoritative and store validated numeric/ISO-date values for range/stat
   queries (`NULL` when unparseable in later rows, e.g. `"N/D"`, disclosing
   `non_numeric_rows` in `table schema` and `table count --stats` so SQLite
   affinity never corrupts `MIN`/`MAX`).
3. **Stdlib `.xlsx` streaming:** Decode Excel serial dates via `xl/styles.xml`
   (`cellXfs`/`numFmtId` + `date1904`); stream `xl/sharedStrings.xml` via
   `ET.iterparse` into a temporary SQLite lookup table when uncompressed strings
   exceed `8 MiB`; align sparse `<c r="D12">` cells by column coordinate; and
   detect multi-row title banners above headers conservatively.
4. **Indexes, FTS5 & candidate joins:** Create B-tree indexes on candidate keys
   and filter columns (`<= 500` distinct values), an FTS5 virtual table over
   identifier/categorical/text columns (higher BM25 weight on key/name/category
   columns than long descriptions), per-column summary stats, and candidate
   joins (`origin: inferred_key`) with recorded cardinality (`one_to_one`,
   `many_to_one`, `many_to_many`).
5. **On-demand content-addressed row anchors:** Unannotated rows add zero state
   to `atlas.sqlite`. Binding a `shared_note` or `precedent` to `table:NAME` or
   `table:NAME#KEY=VAL` stores `(source_path, sheet, key_values, row_sha256,
   raw_row_json)` in `explicit_refs`; `reconcile.py` checks only annotated rows
   on `update` (`relocated` if unchanged, `drifted` with per-column diff if
   modified, and preserved across prose-to-tabular threshold transitions).

**CLI & MCP interface (`table` / `tabella`).**

- `table` / `table list` — list visible tables with row counts, columns,
  candidate joins, source paths, and snapshot hashes.
- `table schema NAME` — column types, original headers, distinct counts,
  `non_numeric_rows`, top filter values, and candidate joins.
- `table query NAME [TEXT] [--where COL=VAL ...] [--min COL=NUM] [--max COL=NUM] [--join TABLE] [--group-by COL] [--sort relevance|COL:asc|COL:desc] [--limit N] [--max-chars B]` —
  - case-insensitive, whitespace-trimmed `--where` matching by default (`--exact`
    for strict binary equality);
  - **filter-aware execution (zero top-K false negatives):** pushes categorical
    `--where` predicates directly into FTS5 column filters / indexed B-tree
    intersection rather than cutting off an unfiltered FTS5 top-K window before
    filtering (empirically verified on 58k-SKU / 1.2M-price catalogs where a
    naive `LIMIT 400` pre-window drops 100% of valid brand/department matches
    for common terms like `"porta"` or `"vite"`).
- `table count NAME [--where ...] [--by COL] [--stats NUM_COL]` — exact SQL
  counts and `min`/`avg`/`max` with the `completeness` provenance block,
  refusing or flagging row-multiplying `many_to_many` joins.

**Federated `consult`, `overview` & high-density `visuals.py` integration.**

- **`consult`:** remains the single universal entry point, querying prose
  `search` in `atlas.sqlite` and running a `<2 ms` probe on visible tables in
  `_atlas/tables.sqlite` (`tabular_matches` preview + pre-filled `table query`
  command alongside prose `passages`, `related`, and `guidance`).
- **`overview` & `panorama.md`:** adds a `Tables` section summarizing each
  visible table, row count, key columns, top categorical groups, numeric ranges,
  and candidate inter-table keys.
- **`visuals.py` (`graph.html` — delivered once Phase 1 + Phase 2 schemas are live):** replaces ad-hoc force hairballs with a calm, offline zero-CDN engineering/governance console (coverage & integrity summary, structured layered topology of sources/tables/candidate joins/dependencies, live role-boundary switcher showing what is visible vs. segregated, and reproducible command/hash evidence inspector) plus role-filtered export (`export --role NAME --output DIR`).

### 1.2 Document Hygiene at Ingestion

1. **Stratified cross-format twin detection.** When two files in the same folder
   share a stem (e.g. `guide.pdf` and `guide.txt` or `guide.md`), compare
   normalized word-set overlap across **stratified start/middle/end spans** plus
   total word-count ratio (`<= 5%` delta). Always report twins in `status` and
   `overview`. When `prefer_text_twins = true` in `atlas.toml`, skip redundant
   PDF extraction (`status = 'skipped_twin'`, SHA-256 kept) only when overlap
   passes and the PDF is not newer than the text twin. Links targeting a
   `skipped_twin` resolve transparently to the active twin.
2. **Heuristic sectioning layered over bounded passages (`origin = 'euristica'`).**
   For unstructured `.txt` sources with zero Markdown headings, emit conservative
   `Piece(level=..., origin='euristica')` headings inside `extract.plain`
   (blank-line framed, no terminal sentence punctuation, `>= 2` coherent
   sections) **while keeping `index.py`'s bounded 160-word passage chunking
   underneath** — preventing multi-thousand-word unsplit `.txt` sections from
   flooding `consult` context budgets, and keeping `reconcile.py` / `readings.py`
   stable when heuristic headings shift. Expand `DOMAIN_GENERIC` / `STOP` with
   Italian functional prepositions (e.g. `verso`, `presso`, `tramite`, `entro`,
   `oltre`) so common prepositions never form spurious cross-file graph anchors.
3. **Inline notice detection (non-executing).** Flag documents whose opening or
   closing lines match operational disclaimer or directive patterns as
   `candidate_notice` metadata in `doctor` / discovery. Per Contract Rules 7 &
   9, these lines **never** execute automatically unless promoted by a named
   owner into `guides/<path>/GUIDE.md` or `roles/<name>.md`.

### 1.3 Universal Filter-Honesty Check ("0 conjunctive in filter -> N elsewhere")

Applies identically to:
- `search` / `consult` with `--scope PATH`
- `table query` / `table count` with one or more `--where` / range filters

Whenever a filtered query returns `0` **conjunctive (`AND`)** matches in-filter
(even when `search` falls back to partial `OR` hits inside the scope), the
engine runs a fast count-only check of the same conjunctive query without the
user-supplied filter, **while strictly preserving all workspace and role
`[visibility]` exclusions**:

- If `elsewhere_allowed > 0`, returns `outside_filter`:
  `{"in_filter": 0, "elsewhere_allowed": N, "top_locations": [...]}` (listing
  alternative column values on tables **only** for categorical columns with
  `distinct_count <= 500`, never high-cardinality keys or PII).
- Excluded/restricted files or tables are **never** counted in `elsewhere_allowed`.

---

## Phase 2 — Consultation Roles (`readonly` vs `admin`) & Adaptive Discovery

### 2.1 Role Configuration (`WORKSPACE/roles/<name>.toml`)

Roles are optional. A workspace with no `roles/` directory behaves identically
to 0.4 (`RULES.md` + `guides/`). Roles support three built-in presets
(`external`, `team`, `admin`) with per-field overrides:

```toml
name = "customer"
preset = "external"              # "external" | "team" | "admin"
permission = "readonly"          # "readonly" | "admin"
description = "External end-user assistance"

[visibility]
include = ["**"]                 # POSIX globs: * single segment, ** recursive
exclude = ["internal/**", "bozze/**", "_*", "ops_notes.txt"]
exclude_tables = []              # additive; tables inherit source_path rules first

[exposure]
# false | "visible_only" (100% of anchors/history must be visible) | true
notes = false
precedents = false
readings = false
workspace_guides = false
allow_guides = []
events = false

[guidance]
voice = "Clear, concise, polite Italian."
rules_file = "roles/customer.md"
```

### 2.2 Engine-Enforced Security Boundaries & Threat Model

Role selection is fixed at process/session startup (`--role NAME` on CLI or
`python atlas.py serve --workspace PATH --role NAME` on MCP) and cannot be
escalated by tool arguments, prompts, or source text.

- **Threat model ([SECURITY.md](../SECURITY.md)):** Hard confidentiality holds
  when the agent interacts **exclusively** through an isolated engine boundary
  (MCP `serve --role NAME` or backend wrapper without shell/filesystem access to
  `WORKSPACE/` or `SOURCE/`). On a local CLI session where the agent has raw
  shell/file access, `--role` acts as a cooperative scope/persona guardrail.
- **Complete mutation gate:** In `readonly`, **all** operations where
  `mutates(args)` is true (notes, links, precedents, guides, lenses/readings,
  insights, bridges, calibration, builds, graph/export) are blocked in the
  engine and omitted from MCP `tools/list`, leaving ~10 read tools plus
  `flag_for_review`.
- **Zero side-channel leaks across derived layers:**
  - `memory.related` and `dependencies` filter out edges targeting excluded
    sources **before** slicing `limit` and computing `omitted` (preventing
    cross-file leaks into internal operator docs);
  - tables inherit `[visibility]` from their `source_path` automatically;
  - MCP `resources` (`synapse://status`, `synapse://notes`, `synapse://events`)
    and `initialize` (`root` guidance) enforce `[visibility]` and `[exposure]`;
  - `census` link resolution reports links to excluded files as unresolved,
    `completeness` computes denominators strictly over the role's visible source
    set, and numeric ID lookups return uniform `"Not found"` errors.

### 2.3 Adaptive Post-`init` Discovery & `role preview`

Extend `doctor --workspace` and `role` CLI without setup fatigue:

1. Summarize indexed structure (`overview`, tables & candidate joins, twins,
   candidate internal files, and `candidate_notice` hits) with zero LLM calls.
2. Branch on **one initial question** (*solo owner*, *internal team*, or
   *external/multi-role*): solo setups skip role configuration entirely; team and
   external setups scaffold `roles/*.toml` from presets and verify boundaries via
   **`role preview NAME`** (listing exact visible vs hidden sources, tables,
   guides, and notes) and `consult "..." --role NAME`.

---

## Phase 3 — `query_bridge`, Review Queue & `calibrate` Workflow

### 3.1 Lexical / Semantic Bridges (`atlas_core/bridges.py`)

A **bridge** maps user vocabulary (synonyms, symptoms, paraphrases, jargon) to
authoritative corpus targets:

- Stored in `bridges` + `bridges_fts` in `atlas.sqlite`, backed up to
  `_atlas/bridges.json` (`uid` content address, monotone `revoked` wins).
- Fields: `id`, `uid`, `phrases` (pipe-separated whole expressions),
  `target_kind` (`terms` | `path` | `section` | `table_filter`), `target_spec`,
  `role` (`*` or role name), `rationale`, `author`, `status` (`proposed` |
  `confirmed` | `review` | `revoked`), `created_at`.
- **Runtime behavior:** Confirmed bridges whose targets satisfy active role
  `[visibility]` expand candidate recall in milliseconds (matching whole
  expressions, never starving exact conjunctive matches), labelled
  `via: bridge #<id>` and never replacing source reading.
- **Structural change tracking:** `update` marks a bridge `review` only when its
  structural target disappears (path removed, heading renamed/gone, or table
  column/filter value absent), surviving routine typo edits or daily price loads.

### 3.2 Redacted Usage Telemetry & Hardened Review Queue

1. **Usage log (`_atlas/usage.jsonl`, opt-in via `atlas.toml`, capped by
   max entries/days/MiB):** Records `session_id` (MCP connection ID, CLI
   `--session`/`SYNAPSE_SESSION`, or rolling 15-min window), `ts`, `role`,
   `command`, `query_redacted`, `filters_redacted`, `hit_count`,
   `conjunctive_hits`, `outside_filter_hits`, `ms`, `refs_read`. Deterministic
   PII scrubbing masks emails, phone numbers, tax IDs/IBANs, and high-cardinality
   key filter values before disk write; never stores source text.
2. **Inert review queue (`_atlas/review_queue.jsonl`):** Appended under lock
   from mechanical friction (`>= 2` zero-hit queries, `>= 6` reformulations, or
   `0` conjunctive in-filter hits with `> 0` allowed elsewhere), rate-limited
   `flag_for_review` (`reason` enum + bounded plain-text `topic`/`note`), and
   manual `flag`. Entries from `readonly` sessions carry
   `trust = "untrusted_external"` and can never trigger automatic visibility
   changes.

### 3.3 `calibrate` Workflow & Portable Skill

`calibrate` keeps deterministic engine aggregation separate from LLM reasoning
and writes **only** after explicit human approval (`--author NAME`, refusing
`agent` on guides, roles, `RULES.md`, and confirmed bridges; logged in `events`):

1. **In-chat admin adjustment:** `bridge --add`, `guide --set`, `precedent`, or
   `role` updates with explicit confirmation.
2. **Post-hoc discovery (`calibrate inspect` + `synapse-calibrate` skill):**
   cross-checks `review_queue.jsonl` + `usage.jsonl` against the index and
   `tables.sqlite` to store numbered proposals (`_atlas/calibrazione.md`),
   approved or rejected cleanly by ID (`calibrate approve 1 3 --author NAME`) or
   batch file (`calibrate apply FILE --author NAME`).
3. **Incremental post-`update` (`calibrate --since-update`):** scopes review
   exclusively to branches, bridges, guides, and precedents affected by changed
   or added sources.

---

## Delivery Order & Cross-Domain Verification

Each phase ships with unit tests, `pack.py`, `evaluate_demo.py`,
`audit_public.py`, `benchmark.py scale` (when touching indexing/graph/memory),
and validation across synthetic demo, unstructured prose procedures, and 1M+ row
relational tabular + prose collections (keeping private corpora strictly in
`local-only/`):

1. **Phase 1:** `tables.py` (`_atlas/tables.sqlite`, stdlib CSV/XLSX streaming,
   filter-aware FTS5/B-tree query planner, content-addressed `table_anchor`,
   `table` CLI/MCP, federated `consult` & `overview`) + stratified twin
   detection + heuristic `.txt` headings over bounded passages + conjunctive
   `outside_filter`.
2. **Phase 2:** `roles.py` (`roles/*.toml` with `[visibility]` + `[exposure]`,
   full side-channel isolation across CLI, MCP tools/resources, `dependencies`,
   `census`, and `completeness`) + adaptive 1-fork `doctor` + `role preview` +
   CTO-grade structured governance/topology `visuals.py` (`export --role`).
3. **Phase 3:** `bridges.py` (`terms`/`path`/`section`/`table_filter` in FTS5) +
   PII-redacted `usage.jsonl` + hardened `review_queue.jsonl` + ID-based
   `calibrate` workflow and portable calibration skill.
