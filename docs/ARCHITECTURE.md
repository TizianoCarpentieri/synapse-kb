# Architecture

## Boundaries

`atlas_core/extract.py` extracts normalized text and declared structure.
`hygiene.py` detects conservative heuristic `.txt` headings (`origin = euristica`),
stratified cross-format twins and non-executing inline `candidate_notice` lines.
`tables.py` streams large `.csv`/`.tsv`/`.xlsx` files into `_atlas/tables.sqlite`
with verbatim cell text, shadow numeric/ISO-date columns, external-content FTS5,
inferred candidate joins and content-addressed row anchors (`table:NAME#KEY=VAL`).
`index.py` stores source revisions, hierarchical nodes and FTS5 search data.
`view.py` verifies sources and returns bounded text, provenance and continuations.
`graph.py` creates candidate dependencies from lexical anchors and conditional
cues; it makes no model calls. `memory.py` owns attributed observations and
derived note/manual links. `reconcile.py` decides where a binding points after
a source changed. `relations.py` types cue sentences and recognises stated
references. `guides.py` returns the owner's guidance for a path; `consult.py` chains search,
section reading, related evidence and guidance into one call.
`census.py` records, while a source is indexed, what its text states: fields,
links, dates, candidate names and relation cues, each with its byte range.
`overview.py` counts and lists those rows and computes what a count was made
on. `readings.py` owns lenses, the ledger of passages read, facts with
verified quotes, and insights. See [OVERVIEW.md](OVERVIEW.md).
`events.py` is the append-only journal. `roles.py` enforces optional per-role
visibility globs, read-only mutation gates and derived-layer exposure boundaries
(`WORKSPACE/roles/<name>.toml`). `bridges.py` stores controlled lexical/semantic
bridges (`bridges` + `bridges_fts`, backed up to `_atlas/bridges.json`) and tracks
structural target validity across `update`. `telemetry.py` handles opt-in PII-redacted
usage logging (`_atlas/usage.jsonl`) and the inert, rate-limited review queue
(`_atlas/review_queue.jsonl`). `calibrate.py` aggregates open friction/flags and
post-update changes into `_atlas/calibrazione.md` for human-approved application.
`mcp_server.py` exposes the
CLI operations over MCP stdio (with immutable startup role binding via `--role`).
`visuals.py` produces offline governance, topology and Obsidian snapshots.
`workspace.py` and `cli.py` implement setup, configuration and command routing.

The extraction/navigation engine was adapted from the author's earlier Atlas
prototype. The experimental graph algorithm was extracted into ordinary source
modules. The portable bundle is now built from those modules; runtime source-code
patching and embedded alternative CLI implementations have been removed.

## Persistence

| Data | Authority / lifecycle |
|---|---|
| Original documents | Evidence; never rewritten by this tool |
| atlas.toml / RULES.md | User configuration and agent policy |
| roles/<name>.toml (+ .md) | Optional consultation roles defining read-only gates, path/table globs, exposure and voice |
| guides/<path>/GUIDE.md | The owner's guidance per folder or document; in the workspace, never in sources |
| sources / nodes / search | Derived index with hashes and provenance |
| tables.sqlite | Derived streaming store for large tabular sources (`status = tabular`), shadow numeric/date columns and inferred join candidates |
| dependencies | Rebuildable heuristic candidates |
| census | Derived from the normalized text, per source; rebuilt when a source changes |
| shared_notes | Durable observations with body, author, status, date and expiry |
| manual_edges / note_links | Derived from durable notes and validated bindings |
| lenses / lens_history | The owner's definitions of what to extract; every version kept |
| lens_reads | Durable ledger: which passage text (path and hash) was declared read under which lens |
| facts / subject_aliases | Durable readings: attributed, proposed or confirmed, revocable; each quote stored with path, byte range and hash |
| insights / reactions | Durable conclusions citing facts, with the coverage at the time and the owner's answers |
| memory.json / appunti_condivisi.md | Generated backups/views; not independently authoritative |
| bridges / bridges_fts / bridges.json | Durable lexical/semantic bridges (`uid` content-addressed, monotone `revoked`) |
| usage.jsonl / review_queue.jsonl | Opt-in PII-redacted consultation telemetry and strictly inert review queue |
| calibrazione.md / calibrazione.json | Generated offline calibration report and numbered proposals awaiting human approval |
| panorama.md / letture.json / letture.md | Generated views of the census and of readings; not independently authoritative |
| visuals/ | Bounded snapshots containing source excerpts; private by default |

A manual binding records source path, full SHA-256, byte range, passage hash,
the passage text and its heading path. Reindexing may change node IDs. After a
source changes, the binding is restored automatically only when the identical
text (whitespace aside) occurs exactly once in the same file under the same
heading path. Changed wording, a renamed heading or a moved file produce a
proposal with a similarity figure and named changes; a person accepts it and
the earlier binding is kept in the note's history. Otherwise the binding stays
stale. Similarity never activates a binding: see EVOLUTION.md for the measurement.

A fact does not point at a node. It stores, for each quote, the source path,
the source hash, the byte range and the quoted text. Whenever facts are
counted or listed each quote is read again from the derived text, through the
same checked read as `read`: at the recorded bytes of the same file
(`exact`), under the same heading path elsewhere (`relocated`), under other
headings (`moved`), or nowhere (`lost`). The same source hash alone is not
trusted, because byte ranges belong to the derived text and a different
extractor moves them. Only the first two states count. The reading ledger
is keyed by path and hash of the passage text, so re-indexing, which changes
node numbers, changes nothing, and an edited passage is unread again.

A census row is deleted and written again with its source, in the index
transaction. Rows are counted with SQL and listed after their text has been
read back from the normalized file and compared with the stored digest.

Every index build, graph build, memory mutation, lens definition, recording,
insight and answer appends a row to `events` in the same transaction. Each row
hashes its predecessor.

Graph rebuilding clears only derived dependencies and link tables. It never
deletes notes. Revocation disables note injection and its manual relationships.
Deleting the generated Markdown cannot silently change memory state.

## Consistency

The database uses WAL. Reading commands take no lock and see one committed
snapshot. Mutations hold an OS-backed lock per index: note operations wait up
to 15 seconds, builds fail at once if another writer is active. Derived text
of a superseded revision is deleted immediately, so a reader that started
before a concurrent update may be told to retry; it never receives other text.
Source indexing commits its SQLite changes transactionally. Graph construction commits
separately and records the index edition. If these phases are interrupted,
edition mismatch prevents stale graph injection. Export is a separate, retryable
operation; no claim is made that the complete filesystem update is atomic.

Direct low-level Python APIs are intended for single-process use; they do not
all acquire the public CLI lock. Sources must remain unchanged during building.
Related-evidence reads validate referenced source hashes; whole-corpus consistency
is checked during update/graph export. Hashes detect changed bytes, not factual truth.

## Graph direction and ranking

An edge A → B means “while reading A, inspect candidate B”. The destination may
contain an exception or prerequisite. It is not a proof that B governs A.
Two resolvers feed it. The lexical one matches English/Italian cue patterns,
distinctive shared phrases and headings (`origin: heuristic`). The reference
one follows what a document states: a Markdown link, a cited file name, or a
cited heading whose title is unique in the corpus (`origin: reference`).
Selection is bounded per node. Its scores are not
calibrated confidence values. Broad or misleading headings remain a known risk.

HTML embeds escaped JSON into a self-contained offline knowledge-graph and governance
console (`viewer.html`) using safe DOM text nodes and inline SVG, with no CDN,
fetch or external script. It provides four views: Overview & Coverage (source
matrix, SHA-256 fingerprints, hygiene notices), Knowledge Graph (interactive
1-hop/2-hop Ego-Graph Explorer, deterministic PageRank centrality, hubs, clusters
and exception density, plus a 3-column System Architecture map), Tabular Catalog
(SQLite schema, numeric stats, categorical profiles and inferred joins), and Role
Security (live role-boundary switcher and blocked cross-boundary leaks).
`export --role NAME --output DIR` writes a physically filtered bundle omitting
hidden sources, tables, edges, notes and other roles. `graph.json` keeps the
bounded `macro` and `micro` snapshots (with `struttura` folder/document hubs
excluded from relationship counts) feeding the Obsidian vault, which mirrors the
source folder tree, adds linked `Tables/` schema notes when tabular datasets are
present, and never overwrites user-created notes.
