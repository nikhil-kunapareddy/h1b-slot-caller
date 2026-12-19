"""Visa slot caller: the Cloudflare Python Worker.

A thin adapter. Every minute the cron calls `scheduled`, which builds the three
pieces slotwatch/core.py needs from the Workers runtime and runs one check:

  cfg   the settings and secrets in core.ENV_NAMES, plus the DRY_* test flags
  kv    the KV namespace bound as STATE
  http  the Workers fetch()

The deployed bundle is exactly three modules: worker.py (main), slotwatch/__init__.py
and slotwatch/core.py. Standard library and runtime builtins only: nothing is vendored.
It deploys with compatibility_flags ["python_workers"] and compatibility date 2026-04-20
(see COMPATIBILITY_DATE in slotwatch/cloudflare.py). From 2026-04-21 the runtime stops
shipping the `workers` module and expects it vendored, so keep the date at 2026-04-20 or
earlier unless the deploy starts vendoring workers-py.
"""

from workers import WorkerEntrypoint, fetch

from slotwatch import core

TEST_FLAGS = ("DRY_RUN", "DRY_CALL_FAIL", "DRY_CALL_STATUS", "DRY_BALANCE", "DRY_MESSAGE_FAIL")


def build_cfg(env) -> dict:
    """Env vars and secrets -> {name: str}. Unset names are left out.

    An unset name raises AttributeError (so getattr returns None); a null one would be
    None or pyodide's jsnull. None of those is a str, so all are skipped.
    """
    cfg = {}
    for name in core.ENV_NAMES + TEST_FLAGS:
        v = getattr(env, name, None)
        if isinstance(v, str):
            cfg[name] = v
    return cfg


class KV:
    """The STATE namespace with core's interface. Reads env.STATE on each call, so a
    missing binding fails inside the check (logged as a crash) rather than here."""

    def __init__(self, env):
        self.env = env

    async def get(self, key):
        v = await self.env.STATE.get(key)
        return v if isinstance(v, str) else None  # a missing key is JS null: pyodide's jsnull, not None

    async def put(self, key, value):
        await self.env.STATE.put(key, value)

    async def delete(self, key):
        await self.env.STATE.delete(key)


async def http(method, url, headers=None, body=None):
    """core's http: returns (status, text). fetch raises on a network failure."""
    opts = {"method": method}
    if headers:
        opts["headers"] = headers
    if body is not None:
        opts["body"] = body
    if method == "GET":
        opts["cf"] = {"cacheTtl": 0}  # never serve the page from Cloudflare's cache
    res = await fetch(url, **opts)
    return res.status, await res.text()


class Default(WorkerEntrypoint):
    async def scheduled(self, controller, env=None, ctx=None):
        # Class entrypoints get env and ctx on self; the env/ctx arguments arrive as None.
        # core.scheduled catches and logs its own errors, and sends the hourly crash message.
        await core.scheduled(build_cfg(self.env), KV(self.env), http)
