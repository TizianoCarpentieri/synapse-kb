# AB_BENCHMARK_NOTES.md — Field A/B evaluation & next engineering priorities

Anonymized engineering notes from a two-round field A/B test comparing an LLM CLI harness consulting a large, real multi-area private corpus through **Synapse KB** against the exact same harness & model operating directly on the raw filesystem.

> **Scope & privacy note:** All corpus names, domain identifiers, file paths and excerpts from the private test corpus are intentionally omitted from this public document. Only structural scale, timings, token behavior and engine-level findings are recorded here so work can continue cleanly across machines.

---

## 1. Test setup (both rounds)

| Parameter | Configuration |
| --- | --- |
| Host hardware | Lightweight Windows x64 laptop (**3.91 GiB RAM**, no local GPU) |
| Runtime | Python `3.12.10`, SQLite `3.49.1` (`FTS5`), `pypdf 6.21.1`, `xlrd 2.0.2` |
| Harness & model | OpenCode CLI (`DeepSeek V4.1 Flash`, low reasoning, `200K` context window) |
| Private test corpus scale | **5,595 sources** (`4,218` extracted prose/code/PDF/HTML/XLSX/PPTX/DOCX, `27` tabular sources → **123 SQL tables**, `49` empty, `1,301` binary); **85,704 passages**; **8.29M words** |
| Workspace answer style | Custom `RULES.md` instructing natural, direct answers (no unsolicited path/reference citations unless asked) |
| Transport tested so far | **CLI shell (`python atlas.py ...`) in both Round 1 and Round 2** (persistent MCP `serve` not yet measured end-to-end in OpenCode) |

---

## 2. Engine metrics before vs after commit `94db118` (measured on the live test index)

| Metric (5,595 sources / 85,704 passages) | Round 1 (`v0.5.0`) | Round 2 (`94db118` + incremental `update`) | Delta |
| --- | ---: | ---: | --- |
| Incremental `update` total time (4 GiB RAM) | `42:23` (cold full build) | **`31:18`** (`102 s` index + `table_vocab` + root summary; `27m 50s` graph v3) | Full re-extraction avoided |
| Dependency edges total (`dependencies`) | `69,149` | **`47,907`** | `-21,242` noise edges |
| Heuristic edges touching `backup`/`history`/`tmp` | `25,016` (`36.3%`) | **`0` (`0.0%`)** | **-100%** (`113` explicit reference edges preserved) |
| `overview` root (JSON, in-process) | `18,201 ms` · `376,089` chars | **`294 ms`** · **`35,336` chars** | **`62×` faster**, **`-90.6%` payload** |
| `consult` T1 (in-process, text) | `970 ms` · `9,078` chars | **`638 ms`** · **`5,890` chars** | **`-34%` latency**, **`-35%` chars**, `0` tabular FP |
| `consult` T3 (in-process, text) | `615 ms` · `10,619` chars | **`338 ms`** · **`7,576` chars** | **`-45%` latency**, **`-29%` chars**, `0` tabular FP |
| Optional Obsidian vault export (`visuals/obsidian`) | `rc=2` (Windows `MAX_PATH` crash at 269 chars) | **`rc=0` OK** (`0` `obsidian_error`) | Resolved |

---

## 3. End-to-end A/B harness comparison (Round 1 vs Round 2 vs Raw Filesystem)

All Round 2 turns were still run **via CLI shell without MCP** (so each `python atlas.py` call still pays ~1–1.5 s cold start).

| Turn | Question class | Raw filesystem | Synapse Round 1 (`v0.5.0` CLI) | Synapse Round 2 (`94db118` CLI, no MCP) | Observed behavior |
| --- | --- | ---: | ---: | ---: | --- |
| **T1** | Multi-doc operational procedure & exceptions (ambiguous phrasing) | `34.4 s` *(generic/wrong domain)* | `53.1 s` *(needed T2 follow-up: `86.8 s` total)* | **`35.7 s`** (`-33%` vs R1) | Found the full fast-path procedure, thresholds and exceptions already on T1; used batch `read` (3 refs per call); `0` tabular false positives. |
| **T3** | Store return policy with critical installed-product exception | `15.6 s` *(hit 100-match grep cap, answered generically from prior knowledge)* | `20.6 s` *(exact policy, noisy tabular FP)* | **`14.5 s`** (`-30%` vs R1; **faster than raw**) | Exact policy + installed-item exception + statutory warranty windows; `0` tabular false positives. |
| **T4** | Cross-lingual operational status timestamp inside JSON (`portali` vs `portals`) | `35.8 s` *(accurate)* | `47.4 s` *(missed search → **escaped to shell + `allow` prompt**)* | **`24.6 s`** (`-48%` vs R1; **`11.2 s` faster than raw**) | **Zero shell escapes, zero `allow` prompts**; stayed inside workspace tools and read the JSON via `atlas.py read`. |
| **T1+T3+T4 subtotal** | **3 matched turns** | **`85.8 s`** *(weak/wrong on T1 & T3)* | **`121.1 s`** *(with shell escape on T4)* | **`74.8 s`** (**`-38%` vs R1, `-13%` faster than raw**) | Even **without MCP**, Synapse beat raw filesystem on **both accuracy and total wall-clock time** across the 3 matched turns. |
| **T6** *(new stress test)* | Obscure acronym + approximate numeric clue spanning sparse files + loose `.xlsx` | — | — | `69.0 s` *(cumulative context reached `99.6K / 50%`)* | Correctly correlated a loose spreadsheet plan and a separate folder inventory, honestly declined to invent the undefined acronym, and matched the approximate number — but exposed token/pagination friction below. |

---

## 4. Five concrete findings from Round 2 (backlog for the next iteration)

These are verified behaviors observed directly in the Round 2 transcript and ready to tackle on a faster machine:

### 1. Lexical ranking (`view.find`) does not yet demote `snapshot_folders`
- **Observed:** Policy v3 removed all `25,016` heuristic **graph edges** touching `backup`/`history`/`tmp`, cleaning up `[RELATED EVIDENCE]`. However, in Round 2 T1, the **#1 passage returned by `consult`** still came from a file inside a `Backup/` directory.
- **Root cause:** `in_snapshot_folder()` is applied in `graph.py`, not in `view.find()` FTS5 ranking.
- **Proposed fix:** In `view.find()`, apply a soft demotion / tie-breaker for sources matching `snapshot_folders(db)` whenever live matches exist (never hiding them completely so direct lookups on backup/history folders still work).

### 2. `table list` is unbounded and caused a large token spike on T6
- **Observed:** On a collection with `123` tables and dozens of inferred joins, calling `python atlas.py table list` dumped an unbounded wall of text (table lines + full join list), contributing significantly to T6 reaching `99.6K` cumulative tokens.
- **Proposed fix:** Add `--max-chars` / pagination (or a compact default grouping tables by `source_path` and capping inferred joins unless `--full` is passed), mirroring the compact `overview` design.

### 3. `read --offset` byte-vs-line confusion by LLMs
- **Observed:** On T6, the model saw `Righe normalizzate 1–40` in a spreadsheet excerpt and called `python atlas.py read "..." --offset 40`, assuming `--offset` was a **line number** rather than a **byte offset** — starting mid-token inside line 1 (e.g. a project code truncated mid-word).
- **Proposed fix:**
  - Clarify explicitly in `read` output, CLI help, and workspace `AGENTS.md` that `--offset` is a **byte cursor** meant to be copied from `Continua: read ... --offset N` (not line numbers).
  - Optionally reject or warn when a manual `--offset` is passed that does not land on a line boundary (or print a short hint when no `continua_offset` was emitted because the whole file already fit).

### 4. Text `overview <facet>` coverage header + agent over-fetching (`--max-chars 30000–40000`)
- **Observed:** On T6, `overview names "..."` still printed a verbose multi-line `NOT READ: ... Read with gaps: ...` prefix on top of a short facet result, and the agent made 11 CLI calls with `--max-chars 30000` / `40000`.
- **Proposed fix:** Keep the default text coverage statement concise in `overview` facet views (matching the compact JSON coverage counts, with full path lists behind `--full`), and advise reasonable `--max-chars` defaults in workspace `AGENTS.md` so sparse-clue exploration does not inflate context unnecessarily.

### 5. Remaining validations to run on a higher-RAM workstation
- **Scale benchmark:** Run `python scripts/benchmark.py scale` before (`e78e7c0`) and after (`94db118`+) — previously interrupted on the 4 GiB RAM laptop due to swap.
- **End-to-end MCP `serve` test (P0.1 / P2.10):** Connect OpenCode via `opencode mcp add synapse` and re-run T1–T6 to measure:
  1. Net latency reduction from eliminating ~1–1.5 s/call CLI cold starts;
  2. Fixed context overhead of exposing all 35 MCP tool schemas (and evaluate whether a compact read-only tool profile for everyday chat harnesses would save system tokens).
- **Scoped `overview` SQL index:** Re-evaluate the covering index experiment on `census` (previously measured on a copy: scoped `overview` names `23.1 s → 2.8 s`, links `12.0 s → 0.11 s`, at a `+32 s` build cost) and decide whether to adopt it cleanly.
- **Self-indexing hygiene note:** When indexing a broad workspace that also contains a checkout of `synapse-kb` itself, synthetic test fixtures in `tests/` can surface as heuristic matches for domain-like test terms unless excluded in the workspace's `atlas.toml`.
