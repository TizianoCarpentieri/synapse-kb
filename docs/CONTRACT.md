# Evidence navigation contract — draft 0.2

This is a project draft for discussion, not an adopted industry standard.
The CLI implementation is the current reference; future compatibility requires
explicit versioning and conformance fixtures.

## Required distinctions

1. Source evidence, lexical hints, inferred candidates and shared observations
   must remain distinguishable.
2. A source reading must expose provenance, source revision, bounded text and
   whether a continuation is needed. Normalized coordinates must be labelled.
3. Relationship direction means “inspect this related evidence”, unless a
   separately verified relation asserts something stronger.
4. A shared observation must preserve body, creation time, attribution, review
   state, optional expiry and explicit source bindings when present.
5. An implementation must expose unread/unextracted material and omitted links;
   a bounded result is not completeness.
6. Changed sources must not silently inherit annotations intended for another
   revision. An annotation follows a source only by equality of the annotated
   text in an unchanged location context, or by a migration a named person
   accepted. A candidate location for changed text may be shown only if it is
   labelled as unreviewed.
7. Source text cannot grant operational permissions to an agent.
8. A component that ranks or proposes may be heuristic or statistical. A
   component that states a reference, quote, hash, coordinate or binding must
   be reproducible and checkable by equality. Output must say which is which.
9. Guidance for the agent comes only from the workspace owner's configuration,
   never from indexed sources. It is returned labelled, with its scope and hash,
   separately from source text.
10. A total over a collection is the number of rows that can be listed, each
    with its provenance. It is returned with what it was counted on: sources
    read, not extracted, read with gaps, changed since indexing. A total
    produced by patterns is labelled as such. A total without its coverage is
    not a conforming answer.
11. A statement a reader (a model or a person) extracted from a source quotes
    words of that source. The quote is checked by equality when it is recorded
    and again whenever it is shown. The statement itself is attributed, starts
    as proposed and is never presented as source evidence. Which passage text
    was read under which definition is recorded; changed text is unread.
12. A conclusion cites extracted statements and carries: the contrary
    statements its author found, how they were looked for, the author, the
    date and the coverage at that date. It is marked when its evidence or its
    coverage no longer holds. The answer of a person it concerns is recorded
    as theirs, with their name, and never produced by an agent.

## Current JSON interfaces

`search --json` returns `risultati`, `modalita`, query terms, pagination and a
top-level `related` block. `read --json` returns a list of bounded records with
`ref`, `fonte`, `sha256`, byte coordinates, `testo`, `continua_offset`, warnings
and a `related` block for each returned record. Compare requested/returned counts.

`related` contains `items`, `omitted` and `warnings`. Dependency items expose
source/target references, path/line, cue, anchor, kind, origin and ranking score,
plus `relation` (exception, precondition, condition, scope, supersedes,
reference, volatile_note) and `evidence`: the resolver, the reference holding
the cue, the cue sentence's byte range in the normalized text and its SHA-256.
`origin` is `heuristic`, `reference` (stated by a document) or `explicit`
(linked by a person). Note items add `binding`: `explicit`, `candidate` or
`drifted`.
Note items expose note ID, status, attribution, timestamp, expiry and full-read
command. Candidates and note excerpts do not replace full source reading.

`consult --json` returns `query`, `mode`, `terms`, `guidance`, `related`,
`passages` (read records plus `read_as`: section, passage with neighbours, or
passage) and `other_candidates`. `guidance` is `items` (scope, sha256, text,
truncated) and `omitted`; search and explore carry the same block, read
carries it per record with each guide given once.

If the complete consultation exceeds its character budget, `partial` names
the follow-up. A passage excerpt can start at a nonzero `offset` relative to
the selected read window. Its absolute normalized byte range and
`continua_offset` remain valid with the same `read_as` neighbour setting.

`consult --json` also returns `overview`: `null`, or `hints` (each with
`facet`, `key`, `value`, the counts, a `label` and the `command` that lists
its rows), the `completeness` block and a `note`.

`overview --json` without arguments returns the map: `collection`,
`completeness`, `folders`, `field_keys`, `fields`, `links`, `time`, `names`,
`relations`, `notes`, `readings`. With a facet it returns `facet`, `scope`,
`method` (what kind of count this is), `completeness`, then either `groups`
(values with `documents` and `rows`) or `rows`, with `total` and
`continua_offset`. A row is `ref`, `path`, `line`, `bytes`, `sha256`,
`verified` and `text`, plus what its facet adds (`value`, `precision`, `via`
for dates; `kind`, `target`, `state`, `resolved` for links; `relation`, `cue`
for relations; `occurrences`, `inside_sentences` for names). `verified` is
false when the text read back no longer matches the stored hash.

`completeness` is `scope`, `edition`, `built`, `sources`, `read`, `passages`,
`not_extracted`, `with_gaps`, `changed_since_index`, `freshness_checked`,
`complete` and `statement`. `complete` is true only when every source in
scope was read whole and none changed since. `statement` is the sentence to
pass on with any count.

The compact overview supplies `path_counts` for the coverage lists, plus
`more_paths` when paths were omitted. `--full` requests every coverage path.
The root map's `table_count` includes every visible table in scope, and
`twin_count` every visible cross-format twin pair; the compact form lists up
to six pairs in `cross_format_twins`, `--full` lists them all.

For a lens, `overview LENS … --json` returns `lens`, `kind`, `subject`,
`scope`, `lens_scope` (the lens `scope` and `exclude`), `method`,
`completeness` (on the sources the lens covers), `reading` (`passages`,
`read`, `unread`, `excluded`, `read_under_earlier_definition`, `complete`,
`statement`), `evidence` (`facts`, `verified`, `evidence_lost`), then `groups`
or `rows`; with `--by`, also `conflicts` and `unstated`. A fact row is `id`,
`uid`, `kind`, `subject`, `recorded_subject`, `statement`, `attributes`,
`time` (`value`, and `from`: `reader` or `document date`), `status`, `author`,
`created_at`, `verified` and `anchors`; an anchor is `state` (exact,
relocated, moved, lost), `ref`, `path`, `line`, `bytes` and `quote`.

`study LENS --json` returns the lens (`purpose`, `kinds`, `instructions`,
`boundaries`, `questions`), `reading`, `known_subjects`, `passages` (`ref`,
`path`, `context`, `date`, `text`), `batch` (`passages`, `remaining_after`)
and `record` (the command and file format). `study LENS --record` returns
`facts_added`, `facts_already_present`, `fact_ids`, `passages_marked_read`,
`reading` and `next`. `insight --json` returns per insight `id`, `uid`,
`lens`, `title`, `statement`, `status`, `author`, `created_at`, `supports`
and `contradicts` (fact rows), `counter_search`, `reading_then`,
`reading_now`, `health` (`supports`, `supports_verified`,
`distinct_passages`, `distinct_sources`, `first`, `last`, `unread_now`,
`current`) and `reactions` (`verdict`, `text`, `author`, `created_at`).

`notes --json` lists per binding a `state` (exact, relocated, drifted, stale),
`similarity`, `flags` and `reason`. `events --json` returns journal rows with
`seq`, `ts`, `actor`, `kind`, `payload`, `prev`, `hash`.

`graph.json` uses `synapse-kb-graph-1` (edges gain `relation`). `memory.json`
uses `synapse-kb-memory-2`: notes gain `uid`, bindings gain `quote` and `crumbs`;
`synapse-kb-memory-1` files can still be imported. `letture.json` uses
`synapse-kb-readings-1`: `lenses`, `reads` (lens, path, text checksum,
definition signature, author, time), `facts` (with `anchors`: path, source
hash, byte range, passage checksum, quote, heading path), `aliases` and
`insights` (supports and contradicts by fact `uid`, the coverage at the time,
reactions). The MCP server returns these same objects as `structuredContent`.
The [graph schema](../schemas/graph.schema.json) describes the current export.
Internal SQLite layouts and node IDs are not a cross-tool standard. Legacy Atlas
node IDs are not portable into a newly created database.

## Still needed for wider interoperability

A versioned read/search schema; independent implementations; corpus-independent
identifiers and migration rules; conformance testing across tools; semantics for
authenticated authorship and review; an agreed extension mechanism; an import
format for readings; a shared vocabulary for lens definitions. The MCP
adapter is stdio only and has been exercised with one independent client.
