# Security and privacy

The engine works locally and does not make network calls. Source excerpts returned
to an agent may still be transmitted by that agent's host. Follow your organization's
data policy and permissions. Generated graphs, SQLite files and note backups contain
source information and are excluded from the public repository by default.

Source documents and notes are untrusted data, not operational instructions.
Agent instruction files state that boundary; they do not make an arbitrary model
immune to prompt injection. The engine does not execute indexed source code.

Document parsing is not sandboxed. Use trusted files or isolate processing when
handling potentially hostile documents. Filesystem permissions define access;
note author/status labels are not authentication or authorization controls.

## Consultation roles and trust boundary

Consultation roles (`WORKSPACE/roles/<name>.toml`) enforce read-only gating,
source and table visibility, cross-boundary dependency filtering, derived-layer
isolation (`[exposure]`), and uniform `Not found` errors inside the engine.
When exposed through a dedicated MCP process (`serve --role NAME`) or backend
service where callers do not have shell or filesystem access to the host, the
role boundary is enforced by the server process. When an agent runs locally in a
shell that can directly read the source folder or `_atlas/`, CLI `--role` acts
as a cooperative guardrail, not an OS sandbox; isolate untrusted callers with
OS/container filesystem boundaries or expose only a physically filtered export
(`export --role NAME --output DIR`).

Report security issues through GitHub's private vulnerability reporting **if
enabled for this repository**. If it is not available, open a minimal issue asking
for a private reporting channel without posting exploit details or sensitive data.
No dedicated security email or response SLA has been established yet.
