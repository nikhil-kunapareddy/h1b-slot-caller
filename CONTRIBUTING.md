# Contributing

## Set up

```sh
git clone https://github.com/nikhil-kunapareddy/h1b-slot-caller.git
cd h1b-slot-caller
python3 -m venv .venv && source .venv/bin/activate
python -m pip install -e ".[dev]"   # Ruff only; the project has no dependencies
```

## Check your change

```sh
python -m unittest discover tests   # about 3 seconds
ruff check . && ruff format .
```

CI runs the same on every push and pull request, on Python 3.9 to 3.13. The tests use trimmed sample pages in
`tests/fixtures/` (the site blocks GitHub's runners): no deploy, no real calls. Run them against the live site with
`SLOTWATCH_LIVE=1 python -m unittest discover tests`. If that fails with "no slot rows found", the site's layout has
changed: update `parse_slots` in `slotwatch/core.py` and the samples.

## Layout

| Path | What it is |
|---|---|
| `worker.py` | Cloudflare Worker entry point: adapts the runtime (env, KV, fetch) to `core` |
| `slotwatch/core.py` | The watcher: reads pages, finds new sightings, calls, messages |
| `slotwatch/cli.py` | The `python3 -m slotwatch` commands |
| `slotwatch/cloudflare.py` | Cloudflare REST client, upload builder, WebSocket client for `logs` |
| `tests/` | `test_core.py` (watcher logic), `test_cli.py` (CLI, upload, WebSocket) |
| `docs/` | User docs, and `diagram.py`, which draws `architecture.svg` |

## Rules the code depends on

- **Standard library only.** The worker deploys exactly `worker.py`, `slotwatch/__init__.py` and
  `slotwatch/core.py`, with nothing vendored. A third-party import breaks the deploy.
- **`core.py` also runs in Pyodide on Cloudflare.** Keep all I/O behind the injected `cfg`, `kv` and `http`: no
  files, sockets, subprocesses or threads.
- **Keep `COMPATIBILITY_DATE` at 2026-04-20 or earlier** (`slotwatch/cloudflare.py`). Later dates drop the built-in
  `workers` module and the worker can't start.
- **Stay inside Cloudflare's free plan:** 10 ms of CPU per run (`logs` shows it) and 1,000 KV writes a day.
- **Secrets never touch disk.** They go from the prompt straight into the HTTPS upload.

To change the diagram, edit `docs/diagram.py`, run `python3 docs/diagram.py`, and commit the SVG too.

## Pull requests

Branch from `main`, add a test for any behaviour change, add a line under *Unreleased* in `CHANGELOG.md`, and open
the pull request. To release: move the *Unreleased* entries under a new version, bump `version` in
`pyproject.toml`, and tag it (`git tag v2.1.0 && git push --tags`).
