# Synapse KB

**Find the rule. Follow the exception. Query the table. Keep the proof.**

A local, zero-embedding, zero-LLM-ingest evidence engine for LLM agents and
custom AI harnesses (`CLI`, `MCP stdio`, and in-process Python SDK). Turn any
folder of documents and multi-million-row CSV/XLSX tables into a verifiable,
role-isolated knowledge base — without vector databases, cloud indexing, or
chunk-blind hallucinations.

**Version `0.5.0`** · Python 3.11+ stdlib + SQLite/FTS5 + optional `pypdf` /
`xlrd`. Zero mandatory ML dependencies, zero engine network calls, zero CDNs.

[Italiano](README.it.md) · [Agent setup](docs/ONBOARDING.md) ·
[Commands](docs/CLI.md) · [v0.5 Design](docs/DESIGN_V05.md) ·
[The view from above](docs/OVERVIEW.md) · [Architecture](docs/ARCHITECTURE.md) ·
[Benchmarks](docs/EVOLUTION.md) · [Limitations](docs/LIMITATIONS.md) ·
[Security](SECURITY.md)

---

## Why Synapse KB instead of standard chunked Vector RAG?

Vector RAG splits files into flat chunks and returns top-K nearest neighbors.
That breaks structurally whenever the right answer depends on an **exception in
another file**, a **count across the whole collection**, **exact filters/joins
over large tables**, or **strict role confidentiality**.

Reproducible offline benchmark (`python scripts/benchmark_rag.py --rows 5000 --markdown`, `llm_calls: 0`, 41 prose files + 15,500 relational CSV rows):

| Task | Synapse KB v0.5 | Flat-Chunk Cosine RAG (top-3) | Why |
|---|---|---|---|
| 1. Cross-file exceptions (20 queries) | **100%** (134 ms) | 0% | Related-evidence graph surfaces cross-file overrides before source text |
| 2. Whole-collection count (truth = 6) | **6** exact + verified (56 ms) | saw 3 / cannot certify | Census + hash-verified rows + `completeness` coverage block |
| 3. Tabular SQL filter + stats (truth = 252) | **252** exact + `outside_filter` (9 ms) | N/A (3 text chunks) | Streaming `_atlas/tables.sqlite` vs prose chunking of CSV rows |
| 4. Role isolation (canary leaks) | **0 / 2** leaks | 2 / 2 leaks | Engine-enforced `[visibility]` globs & `[exposure]` boundaries |
| 5. Synonym mismatch (before -> after bridge) | False -> **True** (147 ms) | Depends on dense embeddings | Honest lexical gap before bridge; deterministic after human `calibrate` |

**Honest boundary — where Vector RAG / dense embeddings still win:**
zero-shot cross-lingual or unseen-paraphrase recall over unstructured prose
when no lexical overlap or confirmed `bridge` exists yet. Synapse KB trades
uncontrolled embedding magic for **equality-checkable evidence**, exact SQL
tables, zero-leak roles, and an auditable human-in-the-loop calibration loop.

---

## Let your agent install and configure it for you

Give this prompt to any agent that has terminal and file access:

> Set up Synapse KB for my documents:
> https://github.com/TizianoCarpentieri/synapse-kb
> Read AGENTS.md and follow it step by step.

The agent handles everything one question at a time:
1. Clones the tool and checks Python 3.11+ / SQLite FTS5 (`doctor`).
2. Asks where your documents live, runs `doctor --source "FOLDER"`, and
   **automatically checks if `.pdf` or legacy `.xls` files are present and
   installs `pypdf==6.21.1` / `xlrd==2.0.1` only when needed**.
3. Creates a **separate workspace** next to your folder without ever moving or
   editing your originals.
4. Indexes prose + streams large CSV/TSV/XLSX files into `tables.sqlite`, flags
   cross-format PDF/TXT twins and inline notices (never auto-executed).
5. Branches on one question (*solo*, *internal team*, or *external/multi-role*),
   collects your `RULES.md`, branch `guides/`, and optional `roles/*.toml`,
   verifies isolation with `role preview`, and proves it on a real question.

---

## Try it in 30 seconds

```sh
git clone https://github.com/TizianoCarpentieri/synapse-kb.git
cd synapse-kb
python atlas.py doctor
python atlas.py init --demo --workspace workspaces/demo
python atlas.py consult "Can I return Orion equipment after 20 days?" --workspace workspaces/demo
python atlas.py overview --workspace workspaces/demo
```

Open `workspaces/demo/_atlas/visuals/graph.html` in any browser for the
offline **Governance & Knowledge-Graph Console** (Overview & Coverage,
1-hop/2-hop Ego-Graph Explorer + PageRank Hubs & Clusters, Tabular Catalog, and
Role Security switcher — zero CDNs, zero external requests), or open
`workspaces/demo/_atlas/visuals/obsidian/` as an Obsidian vault.

---

## Core capabilities (v0.5.0)

### 1. Multi-structure ingestion & honest filtering
- **Streaming tabular engine (`_atlas/tables.sqlite`)**: `.csv`, `.tsv` and
  `.xlsx` files (`>= 200` rows or `>= 512 KiB`, plus relational sibling tables)
  stream in bounded memory with verbatim cell text, validated shadow
  numeric/ISO-date columns, filter-aware FTS5/B-tree query planning, inferred
  candidate joins, and content-addressed row anchors (`table:NAME#KEY=VAL`).
  Tested locally on 58k-SKU / 1.2M-row price catalogs.
- **Federated `consult`**: one call searches prose, reads whole enclosing
  sections, prepends branch guidance + cross-file exceptions/prerequisites/notes
  + compact tabular matches (with filterable columns and ready `table query`
  commands).
- **Universal `outside_filter` honesty**: whenever a scoped search or filtered
  table query gets `0` conjunctive hits, the engine checks allowed items outside
  the filter and reports `elsewhere_allowed` (respecting role visibility and
  low-cardinality columns only).
- **Document hygiene**: stratified PDF/text twin detection (`prefer_text_twins`),
  conservative heuristic headings for unstructured `.txt` over bounded passages,
  and non-executing inline `candidate_notice` detection.

### 2. Whole-collection counts & audited readings (`overview`, `study`, `insight`)
- `overview` (`panorama`) answers *"how many"*, *"which ones"*, *"orphans"*,
  *"broken links"* from exact SQL over indexed census rows, every answer opening
  with its `completeness` coverage block.
- `study LENS` and `insight` record quoted facts checked by exact character
  equality against source passages, tracking read/unread coverage across edits.

### 3. Role-isolated consultation & offline governance console (`role`, `export --role`)
- Optional `WORKSPACE/roles/<name>.toml` policies (`external`, `team`, `admin`
  presets) enforce `readonly` mutation blocking, POSIX `[visibility]` globs
  (`include`, `exclude`, `exclude_tables`), `[exposure]` (`notes`, `precedents`,
  `readings`, `workspace_guides`, `allow_guides`, `events`), and role voice.
- Zero side-channel leaks: cross-boundary dependency edges are filtered before
  `limit` and `omitted`, hidden tables/joins/paths return uniform `Not found`,
  and `export --role NAME --output DIR` generates a physically stripped HTML,
  JSON and Obsidian bundle.
- `role preview NAME` dry-runs exact visible vs hidden sources, tables, joins,
  guides, notes and blocked cross-boundary edges.

### 4. Controlled bridges, PII-redacted telemetry & offline `calibrate`
- **Lexical/semantic bridges (`bridge`/`ponte`)**: map whole user expressions
  to `terms`, `path`, `section` (`PATH#Heading`), or `table_filter`
  (`TABLE:COL=VAL`). Stored in `bridges` + `bridges_fts` with `_atlas/bridges.json`
  backup (`uid` content-addressed, monotone `revoked`). Never starve exact
  conjunctive matches, always labelled `via: bridge #<id>`, structurally tracked
  across `update`.
- **Opt-in redacted telemetry & inert review queue (`flag`/`segnala`, `flag_for_review`)**:
  opt-in `[telemetry] enabled = true` in `atlas.toml` (capped by entries/days/MiB)
  deterministically scrubs emails, IBANs, tax IDs, phones, long IDs, and
  high-cardinality key filter values. `readonly` sessions can append rate-limited
  flags (`trust = "untrusted_external"`) to inert `_atlas/review_queue.jsonl`
  even when telemetry is off, without ever mutating the KB.
- **Human-approved `calibrate`/`calibra`**: `calibrate inspect` (and
  `--since-update`) writes numbered proposals to `_atlas/calibrazione.md`;
  applying `approve`, `apply`, confirmed bridges, `guides/`, `roles/`, or
  `RULES.md` strictly requires a human `--author NAME` (refusing `"agent"`) and
  logs every change in the hash-chained `events` journal. Ships with the
  portable skill [examples/skills/synapse-calibrate/SKILL.md](examples/skills/synapse-calibrate/SKILL.md).

---

## Connecting to custom harnesses (MCP & voice `STT -> LLM -> TTS`)

Avoid spawning a fresh CLI subprocess on every conversational turn. Use either
the **persistent MCP stdio server** or the **in-process Python client** for
~15–290 ms engine responses and hard role isolation:

### MCP stdio server

```json
{
  "mcpServers": {
    "synapse-kb": {
      "command": "python",
      "args": ["/path/to/atlas.py", "serve", "--workspace", "/path/to/ws", "--role", "customer"]
    }
  }
}
```

### In-process Python client (ideal for `STT -> LLM -> TTS` or web backends)

```python
from atlas_core.client import SynapseClient

kb = SynapseClient("workspaces/main", role="customer", session_id="call-42")
system_prompt = "Answer briefly for speech (TTS).\n\n" + kb.system_guidance()
tools = kb.tools_schema()  # MCP/function-calling schemas filtered for `customer`

# Inside your LLM tool loop:
result = kb.call_tool("consult", {"query": "return window for standard items"})
# Or call methods directly:
rows = kb.table_query("products", "70x120", where=["department=SANITARI"], limit=5)
kb.flag("missing installation guide", reason="missing_info")  # inert queue
```

```mermaid
flowchart LR
    S[Read-only Sources] --> I[atlas.sqlite + FTS5 + Census]
    S --> T[tables.sqlite Streaming SQL]
    I --> G[Dependency Graph + Notes + Bridges]
    I --> R[Role Visibility & Exposure Gate]
    T --> R
    G --> R
    R --> A[CLI · MCP stdio · SynapseClient]
    A -. opt-in redacted telemetry & inert flags .-> Q[usage.jsonl + review_queue.jsonl]
    Q --> C[calibrate inspect --since-update]
    C -- human --author approval --> G
```

---

## Build, test and verify

```sh
python -m pip install -r requirements-dev.txt
python pack.py
python -m unittest discover -v
python scripts/evaluate_demo.py
python scripts/benchmark_rag.py --markdown
python scripts/audit_public.py
python -m build
```

`dist/atlas.pyz` bundles the entire engine and `pypdf` into one portable file
(no package installation needed on the target machine; keep license notices —
legacy `.xls` spreadsheets still require `xlrd` if present). For cross-PC
portable workspaces, keep sources in `WORKSPACE/documents/` (`source = "documents"`)
and set `SYNAPSE_KB_DIR` to your `synapse-kb` folder or `atlas.pyz` path so each
workspace's `atlas.py` launcher resolves cleanly on any machine.
An editable or wheel install exposes the `synapse-kb` CLI (`pip install ".[pdf]"`).

MIT License · Third-party notices in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
Indexed documents retain their own rights and are never covered by this license.
