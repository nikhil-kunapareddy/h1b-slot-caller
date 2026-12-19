"""Saved sample pages from checkvisaslots, so the tests don't depend on the live site.

The site answers GitHub's CI runners with HTTP 403, so tests read the trimmed pages in
tests/fixtures/ by default. Set SLOTWATCH_LIVE=1 to test against the live site instead.
"""

from __future__ import annotations

import os
import urllib.error
import urllib.request
from pathlib import Path

from slotwatch.core import BASE_URL, USER_AGENT

FIXTURES = Path(__file__).with_name("fixtures")
LIVE = os.environ.get("SLOTWATCH_LIVE") == "1"


def _fetch(url: str) -> tuple:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, r.read().decode("utf-8")
    except urllib.error.HTTPError as e:
        return e.code, ""


def _sample(url: str) -> tuple:
    if not url.startswith(BASE_URL):
        raise AssertionError(f"tests only read checkvisaslots pages, not {url}")
    slug = url[len(BASE_URL) :].strip("/") or "index"
    path = FIXTURES / f"{slug}.html"
    return (200, path.read_text(encoding="utf-8")) if path.exists() else (404, "")


def get(url: str) -> tuple:
    """(status, html) for a checkvisaslots URL: the saved sample, or the live page with SLOTWATCH_LIVE=1."""
    return _fetch(url) if LIVE else _sample(url)


def cli_http(method, url, *, headers=None, data=None, service="", timeout=30):
    """Stands in for slotwatch.cli.http when the CLI reads checkvisaslots."""
    return get(url)
