# Handoff

This file used to hold a dated project handoff (2026-10-23). It went stale quickly, so it has been retired.

The current handoff is kept with the project owner outside this public repository, because it covers private setup details. Ask the owner for the latest copy before starting new work.

Quick orientation for anyone reading the code:

- `run.py` starts the Flask app (package `jigstream`).
- `jigstream/` holds the app modules and `jigstream/templates/` its pages.
- `tests/` runs with `pytest` from the repo root. Tests use made-up values only.
- `packaging/` and `.github/workflows/` build the Mac, Windows and Android releases on every push to `main`.
