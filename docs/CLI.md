# Commands

Run `python atlas.py COMMAND --help` for complete options. `python atlas.pyz`
and the installed `synapse-kb` entry point use the same parser.

From the repository, pass `--workspace workspaces/main`. From the initialized
workspace, use its `python atlas.py` launcher (which checks `SYNAPSE_KB_DIR`
before falling back to the original engine path, making cross-PC transfers work
without regenerating the launcher), or run `python path/to/atlas.pyz COMMAND --workspace PATH`.
For advanced existing Atlas layouts, `--indice PATH` / `--index PATH` selects an explicit index.

| English | Italian | Purpose |
|---|---|---|
| init | inizia | New empty workspace, external source folder or demo |
| doctor | doctor | Python, FTS5, optional pypdf; with `--source`, pre-check PDFs; with `--workspace`, setup progress & discovery |
| build | prepara | Index a source directory, optionally with --output |
| update | aggiorna | Reuse workspace configuration and rebuild graph |
| consult | consulta | Search, read the matching sections, related evidence, guidance and tabular matches in one call |
| table | tabella | List, inspect schema, query and count large CSV/TSV/XLSX tables in `tables.sqlite` |
| role | ruolo | List, initialize, and dry-run consultation roles in `roles/*.toml` |
| bridge | ponte | Manage controlled lexical/semantic bridges (`terms`, `path`, `section`, `table_filter`) |
| flag | segnala | Append a redacted, rate-limited issue flag to the inert `_atlas/review_queue.jsonl` |
| calibrate | calibra | Inspect telemetry/queue/updates (`_atlas/calibrazione.md`) and apply human-approved changes |
| overview | panorama | The map of the collection; counts with their rows and what they were counted on |
| study | studia | Reading under a lens: next unread passages, recording quoted facts, coverage |
| insight | sintesi | Conclusions that cite facts, with contrary evidence and the owner's answer |
| precedent | precedente | Record an attributed case or compare its scope with another case |
| guide | guida | Show or set the owner's guidance for a folder or document |
| explore | esplora | Structural navigation, H1–H6 and branch references |
| search | cerca | Full-text candidate search |
| read | leggi | Source reading, context, continuations and related evidence |
| annotate | annota | Save an attributed observation, auto or explicit links |
| link | collega | Save an explicit relationship, backed by a durable note |
| dependencies | dipendenze | Inspect candidate links, warnings and omitted count |
| notes | appunti | Full note bodies, binding review, rebind, revocation, import |
| events | eventi | Journal of index and memory changes; chain verification |
| serve | servi | MCP server on stdin/stdout |
| graph | grafo | Export offline HTML, JSON and Obsidian snapshots |
| status | stato | Extraction coverage and memory review state |
| export | esporta | Regenerate the structural Markdown preview |

## Common operations

Connect a multi-turn harness to the persistent stdio server with
`python atlas.py serve --workspace WORKSPACE`. The Python client exposes
`call_tool("explore", {"reference": "folder"})` with the same role boundary.
Folder pages list direct subfolders and source paths. Pass `continua_offset`
as `offset` to continue, then read a relative path or its reference. A page
defaults to 1600 characters as text and 6000 as JSON (`--json`, MCP and the
Python client), because each JSON entry carries every node field.

`consult --max-chars N` budgets the full text or formatted JSON result,
including guidance, related evidence and table matches. A partial result
identifies the need for more evidence. Read the displayed reference with the
returned byte offset and the same neighbour setting to continue an excerpt.
The workspace rules and role guidance determine citation style.

`overview --json` includes exact coverage totals in `completeness.path_counts`
and previews up to six paths per coverage category, six cross-format twin
pairs (`twin_count` is the total) and four tables (`table_count`).
`overview --full --json` expands the table catalogue, twins and coverage paths.
`update` prepares the unfiltered root census aggregates for the current
edition. Scoped and role-bound requests compute their own visible aggregates.

To index project-specific `AGENTS.md` files as source material, set
`include_agents_md = true` at the top level of `atlas.toml` and run
`update`. Explicit exclusions continue to apply. The active workspace's
instructions belong to its configuration.

Folders named `backup`, `history` or `tmp` (any letter case, at any depth)
are treated as copies of other files: the graph keeps their explicit links but
proposes no lexical candidate to or from them, so dated copies cannot fill the
related-evidence slots of the live document; search and read still reach them.
Set `snapshot_folders` at the
top level of `atlas.toml` to change the folder names, or to `[]` when such a
folder holds original documents; the next `update` rebuilds the graph.

```toml
snapshot_folders = ["backup", "history", "tmp", "old"]
```

```sh
python atlas.py consult "words of the question" --workspace workspaces/main
python atlas.py guide --set-file root-guide.txt --workspace workspaces/main
python atlas.py guide "Folder/Sub" --set "What to establish first here." --workspace workspaces/main
python atlas.py guide "Folder/Sub" --workspace workspaces/main
python atlas.py guide --list --workspace workspaces/main
python atlas.py read REFERENCE --section --workspace workspaces/main
python atlas.py read "/absolute/path/of/an/original/file.docx" --workspace workspaces/main
python atlas.py doctor --workspace workspaces/main
python atlas.py search "topic" --workspace workspaces/main --json
python atlas.py read REFERENCE --workspace workspaces/main --vicini 1 --verifica
python atlas.py dependencies REFERENCE --workspace workspaces/main --limit 1000
python atlas.py annotate "Observation" --title "Topic" --collega REFERENCE --author "reviewer" --workspace workspaces/main
python atlas.py link FROM_REFERENCE TO_REFERENCE --note "Why this matters" --workspace workspaces/main
python atlas.py notes 1 --workspace workspaces/main
python atlas.py notes --revoke 1 --workspace workspaces/main
python atlas.py notes --review --workspace workspaces/main
python atlas.py notes --rebind 1 --author "Reviewer name" --workspace workspaces/main
python atlas.py notes --import other/_atlas/memory.json --workspace workspaces/main
python atlas.py events --since 0 --workspace workspaces/main
python atlas.py events --verify --workspace workspaces/main
python atlas.py serve --workspace workspaces/main
python atlas.py update --workspace workspaces/main --verifica
python atlas.py graph --workspace workspaces/main --rebuild
```

References above are placeholders. Use full hash-suffixed passage references
returned by the current index. Manual notes reject invalid references atomically.
`--collega` and `--verso` accept multiple references; a target requires an explicit
source. A document or folder reference is not a valid memory anchor.

Notes default to `--status proposed`. Use `--status confirmed` only for a
deliberately confirmed observation. Confirmation is a label, not proof or
authentication. `--expires YYYY-MM-DD` expires at the end of that date in UTC.
Automatic links can be absent or wrong; inspect linked passages before relying
on them. There is no automatic promotion from proposed to confirmed.

## The whole collection: overview

```sh
python atlas.py overview --workspace workspaces/main
python atlas.py overview fields --workspace workspaces/main
python atlas.py overview fields status --workspace workspaces/main
python atlas.py overview fields status=draft --workspace workspaces/main
python atlas.py overview links --orphans --workspace workspaces/main
python atlas.py overview links --broken --workspace workspaces/main
python atlas.py overview links --to "Folder/page.md" --workspace workspaces/main
python atlas.py overview dates 2025-03 --workspace workspaces/main
python atlas.py overview names "Name" --workspace workspaces/main
python atlas.py overview relations exception --scope "Folder" --workspace workspaces/main
```

Facets: `fields` (`campi`), `links` (`collegamenti`), `dates` (`date`),
`names` (`nomi`), `relations` (`relazioni`), `sources` (`fonti`), or the name
of a lens. `FACET` alone lists its keys with counts; `FACET KEY` lists the
values of one key; `FACET KEY VALUE` or `FACET KEY=VALUE` lists the rows, each
with path, line, reference, byte range and hash. `--limit` and `--offset` page
through rows; the answer gives the total and the next offset. `--scope` counts
on a folder, a document or a section. `--metadata` lists the dates stated in
front matter instead of those written in the text; `--all` also lists names
that appear only at the start of a sentence.

Every answer starts with what it was counted on. A count without that sentence
is not an answer: pass it on. Fields, links and dates are exact counts of what
is written; names and relation cues are pattern matches.

## Reading under a lens: study, insight

```sh
python atlas.py study --workspace workspaces/main
python atlas.py study people --define examples/lenses/people.json --author "Owner name" --workspace workspaces/main
python atlas.py study people --show --workspace workspaces/main
python atlas.py study people --workspace workspaces/main --max-chars 12000
python atlas.py study people --record batch.json --author "reader name" --workspace workspaces/main
python atlas.py study people --alias "Bob=Robert" --kind person --workspace workspaces/main
python atlas.py study people --revoke 12 13 --author "reader name" --workspace workspaces/main
python atlas.py study people --confirm 4 --author "Owner name" --workspace workspaces/main
python atlas.py overview people person --by role --workspace workspaces/main
python atlas.py overview people person --timeline --workspace workspaces/main
python atlas.py overview people person "Robert" --workspace workspaces/main
python atlas.py overview people person --all --workspace workspaces/main
python atlas.py insight --add insight.json --author "reader name" --workspace workspaces/main
python atlas.py insight --workspace workspaces/main
python atlas.py insight 1 --react "their words" --verdict partly --author "Owner name" --workspace workspaces/main
python atlas.py insight --revoke 1 --author "reader name" --workspace workspaces/main
```

A recording is a JSON file (`-` reads standard input):

```json
{"read": ["n12-ab12cd34", "n13-ef56ab78"],
 "facts": [{"kind": "person", "subject": "Robert",
            "statement": "Robert is the writer's brother.",
            "attributes": {"role": "family"}, "time": "2024-03",
            "quotes": [{"ref": "n12-ab12cd34", "quote": "my brother Robert"}]}]}
```

`read` lists every passage that was read, also those that held nothing: that
is what makes a later count complete. Each quote must be in the passage it
cites, the same characters, whitespace aside; otherwise nothing of the file is
saved and the message names the fact. `time` is a day, a month, a year or a
period `A..B`; without it the fact takes the date of its document. An insight:

```json
{"lens": "people", "title": "Robert stops being named",
 "statement": "Robert is named in every entry of 2023 and in none after March 2024.",
 "supports": [3, 8, 15], "contradicts": [22],
 "counter_search": "Read every fact about Robert after March 2024; listed the one that names him."}
```

Facts and insights are stored as proposed, under the name given with
`--author`. `--confirm` and `--react` are a person's acts: they are refused
without a name. An agent must not confirm facts or answer an insight on behalf
of a person. `_atlas/letture.md` and `_atlas/letture.json` are generated views
of everything recorded.

## Case memory: precedent

```sh
python atlas.py precedent --record precedent.json --sources REFERENCE_1 REFERENCE_2 --author "Recorder name" --workspace workspaces/main
python atlas.py precedent 1 --case case.json --workspace workspaces/main
python atlas.py precedent 1 --case case.json --confirm-reuse "Reviewer name" --workspace workspaces/main
python atlas.py notes --revoke 1 --author "Reviewer name" --workspace workspaces/main
```

Example `precedent.json`:

```json
{"speaker": "Ada", "words": "Check the two procedures together for this case.",
 "case_id": "case-17", "session": "session-1", "statement": "Check both procedures.",
 "dimensions": {"client_type": "public"}}
```

The `speaker` said the words and `--author` identifies the recorder. The
default scope is `case`. An expressly granted wider scope can be `conditions`
(with at least one dimension) or `always`. Both require `scope_words` with the
person's words granting that scope. A `case.json` contains `case_id` and
`dimensions`, for example `{"case_id":"case-17","dimensions":{"client_type":"public"}}`.
The comparison reports equal, different or unknown values, and also checks live
source freshness. A named confirmation logs one confirmed reuse and leaves the
scope unchanged. Names are declarations in the local journal. For MCP clients,
`compare_precedent` performs the same read-only check and takes `id`, `case_id`
and `dimensions` directly. `annotate` can already record a proposed precedent
using this payload with `kind: "precedente"` and explicit source references.

## Pagination and budgets

`read --max-chars` budgets the source-reading output. Related evidence has a
separate bounded selection (`--related-limit`, default 6, maximum 50), prepended
to protect it from accidental tail truncation. It is not part of that character
budget. Never truncate CLI output with head/Select-Object and then claim full
reading. Follow `continua_offset` / `--offset`, preserving `--vicini` when used.
Batch JSON reading can return fewer records than requested; compare counts.

`search --tutti` enumerates lexical matches with count, edition and continuation.
Search is not semantic completeness. `--no-graph` is for controlled A/B tests,
not the normal source consultation workflow.

## Recovery

Run `update --ricostruisci --verifica` to regenerate derived text and references.
After any update a note stays bound where its annotated text is found again
unchanged, once, in the same file under the same headings. `notes --review`
lists the others: a `drifted` binding has a proposed passage, a similarity and
the kind of words that changed (`number`, `negation`, `modality`, `condition`,
`context`, `path`); a `stale` one has none. `--rebind` records that the named
person accepted the proposals of one note. An agent must not accept on its own. Do not delete `_atlas/`: it contains durable notes, not
only disposable caches. Back up the whole workspace. `memory.json` is a human
readable backup/export. `notes --import FILE` merges such a file from another
workspace: the same note is never duplicated, a revocation always wins, and a
remote `confirmed` label arrives as `proposed` unless `--keep-status` is given.

## Several agents

Reading commands never wait. Note operations queue for up to 15 seconds behind
another writer; `build`/`update` stop at once if a writer is active. `events
--since N` tells a process what changed after the last sequence number it saw.

## Tabular datasets: table

Large `.csv`, `.tsv` and `.xlsx` sources (`>= 200` data rows or `>= 512 KiB`, plus
relational lookup siblings in the same folder or `[tabular]` overrides in `atlas.toml`)
are streamed into `_atlas/tables.sqlite` instead of prose chunking:

```sh
python atlas.py table list --workspace workspaces/main
python atlas.py table schema NAME --workspace workspaces/main
python atlas.py table query NAME "terms" --where COL=VAL --min PRICE=10 --max PRICE=100 --sort PRICE:asc --workspace workspaces/main
python atlas.py table query NAME "terms" --join OTHER_TABLE --group-by KEY_COL --workspace workspaces/main
python atlas.py table count NAME --where COL=VAL --by GROUP_COL --stats NUM_COL --workspace workspaces/main
```

`--where` matching is case-insensitive and whitespace-trimmed by default (`--exact`
for strict equality). When a filtered query or scoped search returns `0` conjunctive
matches, the engine checks allowed items outside the filter and reports `outside_filter`
when matches exist elsewhere. Observations can bind directly to a specific row with
`annotate "..." --collega "table:NAME#KEY=VAL"`.

## Consultation roles: role

Roles are optional TOML policies in `WORKSPACE/roles/<name>.toml` controlling
`permission` (`readonly` | `admin`), `[visibility]` globs (`include`, `exclude`,
`exclude_tables`), `[exposure]` (`notes`, `precedents`, `readings`,
`workspace_guides`, `allow_guides`, `events`) and `[guidance]` (`voice`, `rules_file`).
Three presets are provided: `external`, `team` and `admin`.

```sh
python atlas.py role list --workspace workspaces/main
python atlas.py role init customer --preset external --exclude "internal/**" --exclude-table margins --voice "Polite customer support." --author "Owner" --workspace workspaces/main
python atlas.py role preview customer --workspace workspaces/main
python atlas.py consult "return policy" --role customer --workspace workspaces/main
python atlas.py export --role customer --output ./customer-bundle --workspace workspaces/main
python atlas.py serve --role customer --workspace workspaces/main
```

Creating a role requires a human `--author` (never `"agent"`). Under an active
`readonly` role, all mutating commands are blocked; hidden paths, tables, joins,
notes and readings return a uniform `Not found` error, cross-boundary dependency
edges are filtered before `limit` and `omitted` counts, and `export --role NAME --output DIR`
writes a physically filtered HTML/JSON/Obsidian bundle with hidden sources omitted.

## Lexical bridges, telemetry and calibration: bridge, flag, calibrate

Confirmed bridges (`bridges` + `bridges_fts` in `atlas.sqlite`, backed up to
`_atlas/bridges.json` with content-addressed `uid` and monotone `revoked`) expand
whole-expression recall in `search`, `consult`, and `table query`/`probe` without
starving exact conjunctive matches, labelling expanded candidates `via: bridge #<id>`.
Only bridges whose target satisfies the active role's `[visibility]` are applied.

```sh
python atlas.py bridge --add --phrases "drywall|gypsum board" --kind terms --target "plasterboard" --for-role "*" --rationale "Customer synonym" --status confirmed --author "Owner" --workspace workspaces/main
python atlas.py bridge --add --phrases "broken item" --kind section --target "public/warranty.md#Defective items" --author "agent" --workspace workspaces/main
python atlas.py bridge --confirm 2 --author "Owner" --workspace workspaces/main
python atlas.py bridge --add --phrases "2-sided enclosure" --kind table_filter --target "products:category=Shower Enclosures" --status confirmed --author "Owner" --workspace workspaces/main
python atlas.py bridge --revoke 2 --author "Owner" --workspace workspaces/main
python atlas.py bridge --review --workspace workspaces/main
```

Usage telemetry (`_atlas/usage.jsonl`) is **opt-in** via `[telemetry]` in `atlas.toml`
(default `enabled = false`), bounded by `max_entries`, `max_days`, and `max_mib`, and
deterministically scrubs emails, IBANs, tax IDs, phone numbers, long numeric IDs, and
high-cardinality tabular key values before writing to disk. Source text is never stored.

```toml
[telemetry]
enabled = true
max_entries = 10000
max_days = 90
max_mib = 10
flag_max_per_session = 5
flag_max_per_hour = 20
```

Any session (including `readonly` roles, even when `usage.jsonl` is disabled) can append
a bounded, PII-redacted flag to the strictly inert `_atlas/review_queue.jsonl` (tagged
`trust = "untrusted_external"` for `readonly` roles, rate-limited):

```sh
python atlas.py flag "missing installation checklist" --reason missing_info --query "how to install" --role customer --workspace workspaces/main
```

Administrators aggregate signals offline and apply changes only with explicit human
approval (`--author NAME`, refusing `"agent"` on `guides/`, `roles/`, `RULES.md`, and
confirmed bridges; every applied change is recorded in `events`):

```sh
python atlas.py calibrate inspect --workspace workspaces/main
python atlas.py calibrate inspect --since-update --workspace workspaces/main
python atlas.py calibrate queue --workspace workspaces/main
python atlas.py calibrate approve 1 3 --author "Owner" --workspace workspaces/main
python atlas.py calibrate reject 2 --author "Owner" --workspace workspaces/main
python atlas.py calibrate apply calibration-batch.json --author "Owner" --workspace workspaces/main
```

A portable agent skill implementing the calibration review loop is shipped at
`examples/skills/synapse-calibrate/SKILL.md`.

## MCP

`serve` reads JSON-RPC from stdin and writes to stdout. Pass `--role NAME` to bind
an MCP server session immutably to a role (omitting disallowed tools and resources
from `tools/list`, `resources/list`, `tools/call` and `resources/read`). Example host entry:

```json
{"mcpServers": {"synapse-kb": {"command": "python",
  "args": ["/absolute/path/to/atlas.py", "serve", "--workspace", "/absolute/path/to/workspaces/main"]}}}
```

For workspace-local configs (such as `.mcp.json` launched with `cwd` set to the
workspace folder), `"args": ["atlas.py", "serve", ...]` invokes the workspace
launcher directly and respects `SYNAPSE_KB_DIR` across machines.

Tools: consult, overview, study, define_lens, record_reading, revoke_facts,
insights, add_insight, answer_insight, guide, search, read, explore,
table_list, table_schema, table_query, table_count,
dependencies, status, notes, compare_precedent, review_bindings, events, annotate, link,
revoke_note, accept_rebind, flag_for_review, bridges, add_bridge, confirm_bridge,
revoke_bridge, calibrate_inspect, calibrate_approve, calibrate_reject, update.
In `readonly` roles, only allowed read tools plus `flag_for_review` (inert review queue,
`readOnlyHint: false`) are exposed; every permanent mutation tool is omitted and blocked.
Results carry the same JSON as `--json`. Resources `synapse://status`, `synapse://notes` and
`synapse://events` can be subscribed to. Host configuration formats differ;
only the Python SDK client has been exercised.

Editing/deleting `appunti_condivisi.md` does not alter the database. Use
`notes --revoke ID`. The generated HTML/Obsidian files are snapshots. CLI note
operations refresh them; if export fails after a successful note mutation, the
response reports that the note was saved/revoked and that export needs retrying.
