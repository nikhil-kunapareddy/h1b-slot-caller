## What this changes

<!-- One or two sentences. Link the issue if there is one. -->

## Checklist

- [ ] `python3 -m unittest discover tests` passes
- [ ] `ruff check .` and `ruff format --check .` pass
- [ ] No new dependencies: standard library only (the worker deploys exactly `worker.py`, `slotwatch/__init__.py`, `slotwatch/core.py`)
- [ ] `slotwatch/core.py` still runs in Pyodide: no file, process or socket access
- [ ] README or `docs/` updated if behaviour or setup changed
- [ ] `CHANGELOG.md` updated under *Unreleased*
