# Known limitations

- Alpha software. Only the execution environments reported in TEST_REPORT.md
  have actually been exercised. A CI matrix being configured is not a passed run.
- No hosted chat, bundled model, automatic LLM host setup or HTTP API. The MCP
  server is stdio only, without authentication, checked against one client;
  subscriptions follow protocol revisions up to 2025-06-18.
- One source root per workspace. Sources on another drive may use absolute paths;
  moving the workspace and external sources independently requires configuration
  review. For cross-PC portable workspaces, keep sources in `WORKSPACE/documents/`
  (`source = "documents"`).
- The generated `atlas.py` launcher checks `SYNAPSE_KB_DIR` first (directory or
  direct `atlas.py` / `atlas.pyz` path) and embeds the original engine path as
  a fallback. It is a convenience launcher, not a self-contained binary: when
  transferring a workspace to another machine, set `SYNAPSE_KB_DIR` or invoke
  the portable `dist/atlas.pyz` bundle directly (`pypdf` is bundled; legacy
  `.xls` files still require `xlrd` in Python).
- Normalized text and bounded passages are stored locally. This is indexing and
  segmentation, even though embeddings and model-based rewrites are absent.
- Lexical search does not translate, understand unseen zero-shot paraphrases, or
  prove absence. Confirmed `bridges` deterministically close recurring vocabulary
  mismatches after human calibration, but do not replace dense semantic
  embeddings for unseen cross-lingual prose queries.
- `inventory()` uses strict `os.walk` error propagation: Synapse KB is designed
  for scoped domain/document folders rather than scanning an entire OS root drive
  containing protected system directories.
- Consultation roles (`roles/*.toml`) provide engine-enforced confidentiality
  when callers interact exclusively through an isolated boundary (`serve --role`
  MCP server or `SynapseClient` without host shell/filesystem access). In a local
  shell session with direct filesystem access, CLI `--role` is a cooperative
  guardrail (see [SECURITY.md](../SECURITY.md)).
- Author/status fields are recorded labels in the local journal, not
  cryptographic authentication. Refusing `--author agent` prevents accidental
  autonomous policy writes, not a hostile local user with write access.
- Dependency detection is heuristic, with English/Italian cue patterns. False
  positives, missing edges and context mistakes are possible. No language-complete
  or cross-domain quality guarantee exists.
- “Self-evolving” means that attributed observations and inert review flags can
  accumulate for offline human calibration (`calibrate`). It does not mean that
  the agent learns verified rules automatically or rewrites authoritative policy.
- A binding survives a source change only where the annotated text is unchanged.
  Proposals for changed text rank by word overlap; the change flags are word
  lists and can miss a reversal expressed differently. Passages annotated with
  0.1 gain their stored text at the first 0.2 update, provided the source has
  not changed since. No legacy Atlas database migration.
- Guidance is shown, labelled and attributed; nothing forces a model to follow
  it or to keep using the tool instead of opening files. `consult` removes
  steps that made agents leave, but adherence on a given host is unmeasured.
- `consult` ranks by lexical match: it reads what search ranks first. When the
  first results are wrong, read the other candidates it lists.
- Relation typing is a pattern grammar over single sentences. It does not
  resolve pronouns, nested conditions or scope across sentences. A cited
  heading is resolved only when its title is unique in the corpus.
- `overview` counts what is written, not what is meant. A field count is the
  number of documents that state the field; a name is a capitalised term, not
  a recognised person; a relation cue is a sentence matching a pattern. Front
  matter is read without a YAML parser (scalars and flat lists). Date and cue
  patterns are English and Italian and work line by line.
- The completeness block covers the indexed collection. Files added after the
  last `update` are not seen; above 5,000 sources the check for files changed
  since the index is skipped and the answer says so.
- `consult` recognises a question about the whole from a list of English and
  Italian words. A question phrased otherwise gets no VIEW FROM ABOVE block:
  call `overview` directly.
- Facts under a lens are a reader's interpretation. The engine checks that the
  quoted words are in the cited passage and that kinds and values are those
  the lens declares. It does not check that the fact follows from the words,
  that nothing was missed, or that a passage declared read was read with
  attention. Two readers can record different facts from the same passage.
- An insight is checked for citations, distinct passages and a stated search
  for the contrary. Nothing verifies that the search was made as stated or
  that the conclusion follows. It is a dated reading; it is not a diagnosis,
  an assessment of a person or professional advice, whatever the lens.
- Reading a collection with an agent sends the passages it reads to that
  agent's model provider. A lens can exclude paths; excluding is the owner's
  decision and must be made before the first batch is served.
- Readings are exported to `_atlas/letture.json` but cannot yet be imported
  into another workspace. Two agents asking `study` at the same moment receive
  the same batch.
- The event journal detects accidental edits, not an attacker with write access.
- Inflection matching is suffix stripping for English and Italian, not a
  linguistic stemmer; it can match unrelated words sharing a prefix.
- No OCR, image interpretation, table geometry reconstruction or spreadsheet
  recalculation. Read original artifacts when their visual structure matters.
- HTML and Obsidian graphs are bounded snapshots, not the entire database. They
  contain source information; do not upload them as public project examples.
- Related-evidence output adds a separate budget above source text. All normal
  text output is not fully localized; inherited extraction diagnostics are Italian.
- The graph builder loads passage metadata/phrases into memory: about 2.1 GiB
  at 65,000 passages on the generated benchmark corpus, and every update
  rebuilds all edges. The browser viewer shows a bounded snapshot (650 sections
  or 950 passages); it was measured in headless Chromium only.
- PDF parsing and document archives are not sandboxed. Resource limits in the
  extractor are not a complete defense against adversarial files.
- Local indexing does not make a cloud model conversation local. Agent tools may
  send returned excerpts to their model provider.

The earlier prototype's counts and timing describe a different private corpus.
They are not included as benchmark evidence for this public package.
