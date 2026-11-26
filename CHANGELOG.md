# Changelog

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
