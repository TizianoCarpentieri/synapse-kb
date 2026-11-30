# Roadmap

## Current focus (`v0.6.0` — Planned)

The next release is a **surgical `v0.6.0`** focused on closing Round 2 field A/B friction ([AB_BENCHMARK_NOTES.md](../AB_BENCHMARK_NOTES.md)) and verified engine defects while keeping `atlas_core/` 100% stdlib and zero-network. See [DESIGN_V06.md](DESIGN_V06.md) for the complete 5-step plan (`S1–S5`), non-goals, and the evidence-gated `v0.7+` reserve.

## Completed public release (`v0.5.0`)

- MIT license confirmed, public diff audited, cross-platform CI configured, portable `dist/atlas.pyz` built, and `v0.5.0` shipped (see [DESIGN_V05.md](DESIGN_V05.md) and [CHANGELOG.md](../CHANGELOG.md)).

## Next reliability work

- Streaming and incremental graph construction (memory independent of corpus
  size; rebuild only what a changed source touches). See EVOLUTION.md.
- Migration of legacy Atlas notes.
- Tests for interrupted graph generation and very large or hostile inputs;
  profiling on representative, non-generated corpora.
- Better calibrated linking, multilingual cues, scoped authority and collision cases.
- Complete English localization and actionable terminal onboarding errors.

## The view from above: what is deliberately not there yet

- Import of readings (`letture.json`) into another workspace, with the same
  rules as note import: union by content address, revocation wins, quotes
  re-checked against the receiving index.
- Batch claims, so that several readers can work through one lens without
  receiving the same passages.
- `capture`: adding a dated text (a conversation, a journal entry) as a new
  source through the tool, so that the owner's own words enter the collection
  with a date instead of being summarised by someone else.
- A YAML subset for nested front matter; cue and date patterns for more
  languages; names that capitalisation does not mark.
- A check that a recorded fact is supported by its quote, made by a second
  reader and stored as that reader's verdict: a proposing layer, never a
  replacement for the equality check.
- Measured extraction quality per model and lens, and the insight test with
  owners' answers (EVALUATION.md).
- Reports for a person who does not use a terminal: the map and the readings
  as one page they can open, with every count linked to its rows.

## Evidence for adoption

- Independent edge annotations and held-out agent A/B evaluations.
- Tested onboarding on multiple agent hosts, with recorded compatibility results.
- Reproducible examples in several domains, using redistributable corpora.
- Stable versioned interfaces, conformance fixtures and an RFC process.
- MCP checks on more hosts and the 2026-07-28 revision; an optional re-ranker
  only after independent labels show where lexical ranking fails.

Becoming a broadly used standard is a long-term goal. No launch name or feature
count can guarantee it; interoperability, useful evidence and community adoption
must establish it.
