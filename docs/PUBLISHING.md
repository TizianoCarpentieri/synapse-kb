# Release checklist (v0.5.0)

Target: https://github.com/TizianoCarpentieri/synapse-kb

This checklist covers local verification, pushing to `origin`, verifying
cross-platform CI, and publishing a GitHub release. No credentials are stored
in this repository.

## 1. Pre-push verification

```sh
python pack.py
python -m unittest discover -v
python scripts/evaluate_demo.py
python scripts/benchmark_rag.py --markdown
python scripts/audit_public.py
python scripts/package_public.py
git diff --check
git status --short
```

Confirm:
- `scripts/audit_public.py` reports `0` failures.
- `workspaces/`, `local-only/`, `dist/`, `build/`, and generated indexes remain
  untracked (`.gitignore`).
- Commit author uses your GitHub-verified or GitHub noreply email.

## 2. Push and verify CI

Inspect remote state before pushing (never force-push):

```sh
git ls-remote --symref origin HEAD
git push origin main
```

Wait for `.github/workflows/ci.yml` to pass across `ubuntu-latest`,
`windows-latest`, and `macos-latest` on Python `3.11`, `3.12`, and `3.13`.

## 3. Publish GitHub release (`v0.5.0`)

Once CI is green:
- Tag and publish release `v0.5.0` from `CHANGELOG.md`.
- Attach `dist/atlas.pyz`, `dist/synapse-kb-public-source.zip`, and
  `dist/SHA256SUMS`.
- Suggested repository About description:
  **Local evidence engine for LLM agents: dependency graphs, streaming SQL over
  1M+ row tables, zero-leak consultation roles, and human-approved offline
  calibration — no vector DB required.**
