# Agent-guided onboarding

## Intended conversation

The user gives an agent the repository link. The agent then:

1. Gets the tool and checks the runtime (`doctor`).
2. Asks where the documents are (existing folder, new one, or the demo). If an
   existing folder is given, runs `doctor --source "FOLDER"` and installs
   `pypdf==6.21.1` automatically when `.pdf` files are present and `pypdf` is
   missing.
3. Agrees a workspace folder next to the documents and creates it.
4. Runs `doctor --workspace` to report prose + tabular coverage, twins,
   non-executing `candidate_notices`, and asks the single audience fork
   (*solo*, *team*, or *external/multi-role*) to scaffold optional `roles/*.toml`
   and verify them with `role preview`.
5. Collects the answer rules (`RULES.md` and optional role voices), or the choice of defaults.
6. Collects guidance for the root and for each folder that needs its own
   procedure (`--author NAME`, never `agent`), saves it and reads it back.
7. Answers one real question with `consult` (and `table query` if applicable),
   citing what it read, and shows the map of the collection (`overview`,
   `_atlas/panorama.md`, `_atlas/visuals/graph.html`).
8. Tells the user how to open the workspace for everyday use, plus persistent
   MCP (`serve --workspace PATH [--role NAME]`), `SynapseClient` for custom/voice
   harnesses, and offline calibration (`examples/skills/synapse-calibrate/SKILL.md`).

`python atlas.py doctor --workspace PATH` reports which of these are done and
the single next step, so the flow can be resumed by any agent in any session.
The repository AGENTS.md defines this flow. Generated workspace instructions
define everyday use. Existing rules and source files are never overwritten.
The terminal `init` wizard is an alternative, not an LLM conversation itself.

## Configuration

`atlas.toml` stores schema, source location, indexing profile and exclusions.
Paths on the same drive are relative; a source on another Windows drive uses an
absolute path and must be reconfigured when moved. `RULES.md` contains the user's
chosen rules, separate from source evidence.

### Portable cross-PC workspaces (`source = "documents"` & `SYNAPSE_KB_DIR`)

Keep a workspace outside an external source folder when indexing a live
directory on one machine. Each workspace connects one source root (use a common
parent folder with exclusions or separate workspaces for multiple roots; there is
no federation in this alpha).

For a **self-contained, cross-PC portable workspace** (e.g. synced or copied
between machines without breaking `load_workspace()` or `check_source()`):

- Place the source files inside `WORKSPACE/documents/` (`init --empty` or
  pre-populate `WORKSPACE/documents/` and run `init --source "WORKSPACE/documents"`),
  so `atlas.toml` stores `source = "documents"` and `_atlas/atlas.sqlite` stores
  `meta.root = "../documents"`. Because both paths are internal to the workspace,
  moving or copying the workspace folder to another directory or PC preserves
  every hash check (`check_source()`) and needs zero path reconfiguration.
- If `WORKSPACE/documents/` is a snapshot copy of files maintained in an
  upstream folder or Git repository, upstream edits do not propagate
  automatically: copy updated source files into `WORKSPACE/documents/` before
  running `update`.
- If migrating an existing external-source workspace into `WORKSPACE/documents/`
  while keeping existing notes, bridges, event history, and telemetry in `_atlas/`,
  create a fresh workspace unless you also align both `atlas.toml`
  (`source = "documents"`) and `atlas.sqlite` `meta.root` (`"../documents"`),
  because `index.py` refuses to `update` an index whose recorded `root` resolves
  to a different folder.

For the **engine executable / launcher**:

- `init` writes a small `WORKSPACE/atlas.py` launcher that supplies `--workspace`
  automatically from any working directory. It checks the `SYNAPSE_KB_DIR`
  environment variable first (accepting either a `synapse-kb` repository folder
  containing `atlas.py` / `atlas.pyz`, or a direct path to `atlas.py` / `atlas.pyz`),
  and otherwise falls back to the engine path recorded when the workspace was
  initialized (exiting with status `2` and a setup message if that path is absent).
- When transferring a workspace to another machine where the repository lives in a
  different path, you do **not** need to edit or regenerate `WORKSPACE/atlas.py`:
  set `SYNAPSE_KB_DIR` once in that machine's environment (pointing to your local
  `synapse-kb` checkout or `atlas.pyz`), or invoke the portable archive directly:
  `python path/to/atlas.pyz COMMAND --workspace "WORKSPACE"`.
- `dist/atlas.pyz` (`python pack.py`) bundles `atlas_core` and `pypdf` into a
  single file with no `pip install` needed for prose or `.pdf` extraction; if a
  collection includes legacy `.xls` spreadsheets, `xlrd` must still be installed
  in that machine's Python environment.

In MCP host configs (such as `.mcp.json` launched with `cwd` set to the
workspace folder), `"command": "python"` with `"args": ["atlas.py", "serve", ...]`
uses the workspace launcher directly and inherits `SYNAPSE_KB_DIR` from the host
environment when present.

## Guidance by branch

`RULES.md` says how to answer everywhere. A guide says how to proceed in one
branch: what to establish first and where to go next. Guides live in
`WORKSPACE/guides/<path>/GUIDE.md`, mirror the folder tree of the documents and
are saved with `guide "PATH" --set-file FILE` (no path: the root). Every search,
read, explore and consult returns the guides from the root down to the text it
returns, general first. A file called GUIDE.md inside the documents is an
ordinary document: only the workspace owner's folder can hold guidance.
Whether a model follows a guide is up to the model; the tool makes sure it is
shown, labelled and attributed.

## Lenses

A lens is the owner's definition of what a reader should extract from every
passage of a scope: kinds of fact, their attributes, what to leave alone. It
is not needed to consult documents and is not part of the setup. Propose one
when the user asks something no document states in so many words ("who are
the people in these notes", "what keeps coming back", "which rules have no
exception"). Before defining it, agree with the user:

- which folders it covers and which documents it must never serve
  (`scope`, `exclude`): everything served is read by the agent's model;
- what it must not interpret (`boundaries`): health, legal positions, other
  people's intentions;
- how many distinct passages a conclusion needs (`min_support`).

Samples are in [examples/lenses](../examples/lenses). A reading of a large
collection takes many batches; the tool remembers where it stopped, so it can
be resumed in any session by any agent. [OVERVIEW.md](OVERVIEW.md) describes
the loop.

## User rules that are worth collecting

- Role and target audience; answer language, style and citation requirements.
- Which documents are authoritative and how to handle conflicting versions.
- Discriminating scope questions appropriate to the domain.
- Whether the chosen model may receive source excerpts.
- When the agent should propose a shared observation and who can confirm it.

The memory CLI records an author label; it does not authenticate people or enforce
roles. Filesystem permissions and the agent host remain the access boundary.

## Host compatibility

AGENTS.md is an [open instruction format](https://agents.md/). Discovery, scope,
reload behavior and shell permissions differ between agent hosts. This alpha
includes a neutral prompt and local instructions, not certified integrations.
No tool name, model name, provider credit or automatic commit trailer is required.
If discovery fails, explicitly ask the agent to read the relevant AGENTS.md and
RULES.md. Verify its first actual search/read commands, not just its promise.
