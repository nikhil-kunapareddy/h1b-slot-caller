"""Visa slot caller: the watcher's logic, shared by the Cloudflare Worker and the CLI.

Every minute: read checkvisaslots' public "latest availability" page for each
configured visa type, phone you through Twilio when a post shows a new sighting,
and message you (SMS, Telegram or ntfy) when something goes wrong.

Standard library only, so the same file runs in CPython (CLI, tests) and in Pyodide
(Cloudflare Python Workers). All I/O is injected:

  cfg   dict of settings and secrets (VISA_TYPES, TWILIO_SID, ...), all strings
  kv    object with  async get(key) -> str | None,  async put(key, value: str),  async delete(key)
  http  async (method, url, headers: dict | None, body: str | None) -> (status: int, text: str)
        raises on network failure
"""

from __future__ import annotations

import base64
import json
import random
import re
import string
import time
import traceback
from datetime import datetime, timezone
from urllib.parse import urlencode

BASE_URL = "https://checkvisaslots.com/latest-us-visa-availability/"
USER_AGENT = "Mozilla/5.0 (personal visa slot watcher)"
CLI = "python3 -m slotwatch"  # how people run the CLI; used in messages

FAILS_BEFORE_ALERT = 3  # 3 failed checks in a row (~3 min) = tell you
FAIL_REPEAT_MS = 6 * 3600_000  # still failing: remind every 6 hours
BROKEN_CALL_GAP_MS = 24 * 3600_000  # no message channel: one "broken" call a day instead
HEARTBEAT_MS = 30 * 60_000  # save "last run" at most every 30 min (KV free tier: 1000 writes/day)
TWILIO_CHECK_MS = 24 * 3600_000  # check Twilio login + credit once a day
CALL_FOLLOW_MS = 15 * 60_000  # follow a call's outcome for 15 min
MISSED = ("busy", "no-answer", "failed", "canceled")

# Settings and secrets the worker reads from its environment.
ENV_NAMES = (
    "VISA_TYPES",
    "WATCH",
    "REPEAT_GAP_MIN",
    "NOTIFY",
    "LOW_BALANCE",
    "TWILIO_SID",
    "TWILIO_TOKEN",
    "TWILIO_FROM",
    "TO_NUMBER",
    "TELEGRAM_TOKEN",
    "TELEGRAM_CHAT_ID",
    "NTFY_TOPIC",
    "NTFY_SERVER",
)


# ---------- small helpers ----------
def now_ms() -> int:
    return int(time.time() * 1000)


def iso(ms: float) -> str:
    """Milliseconds since epoch -> "2030-01-01T12:00:00.000Z"."""
    ms = int(ms)
    return datetime.fromtimestamp(ms // 1000, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S") + f".{ms % 1000:03d}Z"


def parse_iso(s) -> int:
    """ISO timestamp -> milliseconds since epoch; 0 if missing or unreadable."""
    if not isinstance(s, str) or not s:
        return 0
    try:
        d = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return 0
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return int(d.timestamp() * 1000)


def _num(v) -> float:
    """Numbers and numeric strings pass; anything else is 0."""
    if isinstance(v, bool):
        return int(v)
    try:
        n = float(v)
    except (TypeError, ValueError):
        return 0
    if n != n or n in (float("inf"), float("-inf")):
        return 0
    return int(n) if n.is_integer() else n


def _setting(cfg: dict, key: str, default: float) -> float:
    v = cfg.get(key)
    return default if v is None else _num(v)


def round_half_up(x: float) -> int:
    """Rounds halves up. Python's round() rounds them to the nearest even number."""
    return int(x + 0.5) if x >= 0 else -int(-x + 0.5)


# ---------- the page ----------
def visa_types(cfg: dict) -> list:
    raw = cfg.get("VISA_TYPES") or "h-1b-regular"
    lst = [s.strip().lower() for s in raw.split(",")]
    lst = [s for s in lst if re.fullmatch(r"[a-z0-9-]+", s)]
    return lst or ["h-1b-regular"]


def page_url(slug: str) -> str:
    return f"{BASE_URL}{slug}/"


_EMPTY = re.compile(r'\\?"slots\\?":\[\]')
_ROW_ESCAPED = re.compile(r'\{\\"visa_location\\".*?\}')
_ROW_PLAIN = re.compile(r'\{"visa_location".*?\}')


def parse_slots(html: str) -> list:
    """The page embeds its table as JSON inside Next.js flight data, e.g.
    {\\"visa_location\\":\\"HYDERABAD VAC\\",\\"visa_type\\":\\"H-1B (Regular)\\",
     \\"createdon\\":\\"2026-12-02 02:56:14\\",\\"no_of_dates\\":8,\\"no_of_apnts\\":7}

    Returns one dict per post (the newest row for each): loc, type, seen, dates, appts.
    Raises ValueError if no rows can be found.
    """
    if _EMPTY.search(html):
        return []  # page is fine, just no rows
    raw = _ROW_ESCAPED.findall(html) or _ROW_PLAIN.findall(html)
    by_loc: dict = {}
    for r in raw:
        try:
            o = json.loads(r.replace('\\"', '"'))
        except ValueError:
            continue
        if not isinstance(o, dict):
            continue
        if not isinstance(o.get("visa_location"), str) or not isinstance(o.get("createdon"), str):
            continue
        s = {
            "loc": o["visa_location"].strip().upper(),
            "type": o["visa_type"] if isinstance(o.get("visa_type"), str) else "",
            "seen": o["createdon"],  # "YYYY-MM-DD HH:MM:SS" in UTC; sorts correctly as a string
            "dates": _num(o.get("no_of_dates")),
            "appts": _num(o.get("no_of_apnts")),
        }
        prev = by_loc.get(s["loc"])
        if prev is None or s["seen"] > prev["seen"]:
            by_loc[s["loc"]] = s
    if not by_loc:
        raise ValueError("no slot rows found; the page layout may have changed")
    return list(by_loc.values())


# ---------- words ----------
def spoken(loc: str) -> str:
    """ "HYDERABAD VAC" -> "Hyderabad biometrics", "CHENNAI" -> "Chennai consulate interview"."""
    clean = re.sub(r"\s+", " ", re.sub(r"[^A-Z ]", " ", loc)).strip()
    is_vac = re.search(r"\bVAC$", clean) is not None
    city = re.sub(r"\s*VAC$", "", clean).lower()
    city = re.sub(r"\b\w", lambda m: m.group(0).upper(), city)
    return f"{city} biometrics" if is_vac else f"{city} consulate interview"


def spoken_type(t: str) -> str:
    """ "H-1B (Regular)" -> "H 1B", "B1/B2 (Dropbox)" -> "B1 B2 dropbox"."""
    dropbox = " dropbox" if re.search("dropbox", t, re.I) else ""
    t = re.sub(r"\(.*?\)", "", t)
    t = re.sub(r"[-/]", " ", t)
    return re.sub(r"\s+", " ", t).strip() + dropbox


def _interview_first(slots: list) -> list:
    return sorted(slots, key=lambda s: s["loc"].endswith("VAC"))  # stable: keeps page order otherwise


def _plural(n, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


def alert_text(slots: list) -> str:
    parts = []
    for s in _interview_first(slots):
        typ = f"{spoken_type(s['type'])}, " if s.get("type") else ""
        parts.append(f"{typ}{spoken(s['loc'])}, {_plural(s['dates'], 'date')}")
    return f"Visa slot alert. {'. '.join(parts)}. Open the visa portal now."


def slot_summary(slots: list) -> str:
    """Short written version for messages: "H-1B (Regular) CHENNAI: 1 date; ..."."""
    return "; ".join(
        f"{s['type'] + ' ' if s.get('type') else ''}{s['loc']}: {_plural(s['dates'], 'date')}"
        for s in _interview_first(slots)
    )


def speech_safe(t: str) -> str:
    """Page data is untrusted: keep only plain speech characters so nothing can inject TwiML."""
    return re.sub(r"[^A-Za-z0-9 ,.:']", " ", t)


# ---------- Twilio, messages, page fetch ----------
async def _twilio(cfg: dict, http, path: str, params: dict | None = None) -> dict:
    for k in ("TWILIO_SID", "TWILIO_TOKEN"):
        if not cfg.get(k):
            raise RuntimeError(f"missing secret {k}")
    auth = base64.b64encode(f"{cfg['TWILIO_SID']}:{cfg['TWILIO_TOKEN']}".encode()).decode()
    headers = {"Authorization": f"Basic {auth}"}
    body = None
    if params is not None:
        headers["Content-Type"] = "application/x-www-form-urlencoded"
        body = urlencode(params)
    url = f"https://api.twilio.com/2010-04-01/Accounts/{cfg['TWILIO_SID']}/{path}"
    status, text = await http("POST" if params is not None else "GET", url, headers, body)
    if not 200 <= status < 300:
        msg = text
        try:
            j = json.loads(text)
            code = f" (code {j['code']})" if j.get("code") else ""
            msg = f"{j.get('message') or text}{code}"
        except (ValueError, AttributeError):
            pass
        raise RuntimeError(f"Twilio HTTP {status}: {msg[:300]}")
    return json.loads(text)


def _dry_sid() -> str:
    return "CAdry" + "".join(random.choices(string.ascii_lowercase + string.digits, k=10))


async def place_call(cfg: dict, http, text: str, log=print) -> str:
    """Rings TO_NUMBER and reads `text` 3 times. Returns the Twilio call SID."""
    safe = speech_safe(text)
    twiml = f'<Response><Pause length="1"/><Say loop="3">{safe}</Say></Response>'
    if cfg.get("DRY_RUN"):
        if cfg.get("DRY_CALL_FAIL"):
            raise RuntimeError(cfg["DRY_CALL_FAIL"])
        log(f"[dry-run] would call: {safe}")
        return _dry_sid()
    for k in ("TWILIO_FROM", "TO_NUMBER"):
        if not cfg.get(k):
            raise RuntimeError(f"missing secret {k}")
    call = await _twilio(cfg, http, "Calls.json", {"To": cfg["TO_NUMBER"], "From": cfg["TWILIO_FROM"], "Twiml": twiml})
    log(f"called: {safe}")
    return call["sid"]


async def _call_status(cfg: dict, http, sid: str) -> str:
    if cfg.get("DRY_RUN"):
        return cfg.get("DRY_CALL_STATUS") or "completed"
    return (await _twilio(cfg, http, f"Calls/{sid}.json"))["status"]


async def _twilio_balance(cfg: dict, http):
    if cfg.get("DRY_RUN"):
        return {"balance": float(cfg["DRY_BALANCE"]), "currency": "USD"} if cfg.get("DRY_BALANCE") else None
    b = await _twilio(cfg, http, "Balance.json")
    return {"balance": float(b["balance"]), "currency": b["currency"]}


async def send_message(cfg: dict, http, text: str, log=print) -> str:
    """Sends an error/status message on the configured channel. Returns "sent", or "none" if no channel."""
    channel = (cfg.get("NOTIFY") or "none").lower()
    if channel == "none":
        return "none"
    body = f"Visa slot watcher: {text}"
    limit = 320 if channel == "sms" else 1000
    if len(body) > limit:
        body = body[: limit - 3] + "..."
    if cfg.get("DRY_RUN"):
        if cfg.get("DRY_MESSAGE_FAIL"):
            raise RuntimeError(cfg["DRY_MESSAGE_FAIL"])
        log(f"[dry-run] would message ({channel}): {body}")
        return "sent"
    if channel == "sms":
        await _twilio(
            cfg, http, "Messages.json", {"To": cfg.get("TO_NUMBER"), "From": cfg.get("TWILIO_FROM"), "Body": body}
        )
    elif channel == "telegram":
        if not cfg.get("TELEGRAM_TOKEN") or not cfg.get("TELEGRAM_CHAT_ID"):
            raise RuntimeError("missing secret TELEGRAM_TOKEN or TELEGRAM_CHAT_ID")
        payload = {"chat_id": cfg["TELEGRAM_CHAT_ID"], "text": body, "disable_web_page_preview": True}
        status, resp = await http(
            "POST",
            f"https://api.telegram.org/bot{cfg['TELEGRAM_TOKEN']}/sendMessage",
            {"Content-Type": "application/json"},
            json.dumps(payload),
        )
        if not 200 <= status < 300:
            raise RuntimeError(f"Telegram HTTP {status}: {resp[:200]}")
    elif channel == "ntfy":
        if not cfg.get("NTFY_TOPIC"):
            raise RuntimeError("missing secret NTFY_TOPIC")
        server = cfg.get("NTFY_SERVER") or "https://ntfy.sh"
        status, resp = await http(
            "POST",
            f"{server}/{cfg['NTFY_TOPIC']}",
            {"Title": "Visa slot watcher", "Priority": "high", "Tags": "warning"},
            text,
        )
        if not 200 <= status < 300:
            raise RuntimeError(f"ntfy HTTP {status}: {resp[:200]}")
    else:
        raise RuntimeError(f'unknown NOTIFY channel "{channel}"')
    log(f"messaged ({channel}): {body}")
    return "sent"


async def fetch_page(http, slug: str) -> str:
    status, text = await http("GET", page_url(slug), {"User-Agent": USER_AGENT, "Accept": "text/html"}, None)
    if not 200 <= status < 300:
        raise RuntimeError(f"page returned HTTP {status}")
    return text


# ---------- one check ----------
async def run_check(cfg: dict, kv, http, *, pages: dict | None = None, now: int | None = None, log=print) -> dict:
    """One check. `pages` ({slug: html}) and `now` (ms) are injectable for tests.

    State lives in KV under "state", so a redeploy carries on without re-recording.
    """
    now = now_ms() if now is None else int(now)
    raw_state = await kv.get("state")
    state = json.loads(raw_state) if raw_state else {}
    if not isinstance(state, dict):
        state = {}
    for k, empty in (("seen", dict), ("lastCall", dict), ("seeded", list), ("notified", dict), ("pendingCalls", list)):
        if not state.get(k):
            state[k] = empty()
    stamp = iso(now)
    changed = False

    async def notify(text: str, key: str | None = None, repeat_ms: int = 0) -> str:
        """Message you, unless the same `key` was sent within `repeat_ms`.
        Returns "sent" | "none" (no channel) | "throttled" | "failed"."""
        nonlocal changed
        if key and now - state["notified"].get(key, 0) < repeat_ms:
            return "throttled"
        try:
            if await send_message(cfg, http, text, log) == "none":
                return "none"
            if key:
                state["notified"][key] = now
            changed = True
            return "sent"
        except Exception as e:  # noqa: BLE001 - any channel failure is reported the same way
            state["lastNotifyError"] = f"{stamp} {e}"
            log(f"message failed: {e}")
            if key:
                state["notified"][key] = now - max(0, repeat_ms - 30 * 60_000)  # retry in 30 min, not every run
            changed = True
            return "failed"

    # 1. Test requested by the CLI: {"id": "...", "call": true, "message": true}
    test_raw = await kv.get("test")
    if test_raw:
        await kv.delete("test")
        try:
            req = json.loads(test_raw)
        except ValueError:
            req = None
        if not isinstance(req, dict):
            req = {"id": test_raw, "call": True}
        result = {"id": str(req.get("id")), "at": stamp}
        if req.get("call"):
            try:
                sid = await place_call(cfg, http, "This is a test call from your visa slot watcher. It works.", log)
                state["pendingCalls"].append({"sid": sid, "at": now, "text": "the test call"})
                result["call"] = {"ok": True}
            except Exception as e:  # noqa: BLE001
                result["call"] = {"ok": False, "error": str(e)}
        if req.get("message"):
            try:
                r = await send_message(cfg, http, "test message. Error messages will arrive here.", log)
                result["message"] = {"ok": False, "error": "no message channel is set"} if r == "none" else {"ok": True}
            except Exception as e:  # noqa: BLE001
                result["message"] = {"ok": False, "error": str(e)}
        state["lastTest"] = result
        changed = True

    # 2. Follow up on recent calls: message you if one didn't connect.
    if state["pendingCalls"]:
        keep = []
        for c in state["pendingCalls"]:
            if now - c["at"] < 60_000:
                keep.append(c)
                continue
            try:
                status = await _call_status(cfg, http, c["sid"])
            except Exception:  # noqa: BLE001
                if now - c["at"] < CALL_FOLLOW_MS:
                    keep.append(c)
                continue
            if status in MISSED:
                await notify(f"a call didn't connect ({status.replace('-', ' ', 1)}). It was about {c['text']}.")
            elif status != "completed" and now - c["at"] < CALL_FOLLOW_MS:
                keep.append(c)  # still queued or ringing
        if len(keep) != len(state["pendingCalls"]):
            changed = True
        state["pendingCalls"] = keep

    # 3. Read the pages.
    slots = []
    errors = []
    ok_slugs = []
    for slug in visa_types(cfg):
        try:
            html = pages.get(slug) if pages is not None else await fetch_page(http, slug)
            if not isinstance(html, str):
                raise RuntimeError("no page")
            for s in parse_slots(html):
                slots.append({**s, "key": f"{slug}|{s['loc']}", "slug": slug})
            ok_slugs.append(slug)
        except Exception as e:  # noqa: BLE001
            errors.append(f"{slug}: {e}")

    if errors:
        state["fails"] = state.get("fails", 0) + 1
        if not state.get("failingSince"):
            state["failingSince"] = stamp
        state["lastError"] = f"{stamp} {'; '.join(errors)}"
        log(f"check failed ({state['fails']} in a row): {'; '.join(errors)}")
        if state["fails"] <= FAILS_BEFORE_ALERT:
            changed = True
        if state["fails"] >= FAILS_BEFORE_ALERT:
            mins = max(1, round_half_up((now - parse_iso(state["failingSince"])) / 60_000))
            r = await notify(
                f"can't read checkvisaslots for {mins} min ({'; '.join(errors)}). New slots won't reach you "
                "until this clears. You'll get a message when it's working again.",
                "fetch",
                FAIL_REPEAT_MS,
            )
            if r == "sent":
                state["failAlerted"] = True
            if r in ("none", "failed") and now - state.get("lastBrokenCall", 0) > BROKEN_CALL_GAP_MS:
                try:
                    await place_call(
                        cfg,
                        http,
                        "Your visa slot watcher can't read the slot website. Check its status on your computer.",
                        log,
                    )
                    state["lastBrokenCall"] = now
                    state["failAlerted"] = True
                except Exception as e:  # noqa: BLE001
                    state["lastError"] += f" | broken-alert call failed: {e}"
                changed = True
    elif state.get("fails"):
        if state.get("failAlerted"):
            await notify(
                f"working again. It couldn't read the site from {state['failingSince'][11:16]} to {stamp[11:16]} UTC."
            )
        state["fails"] = 0
        state.pop("failingSince", None)
        state.pop("failAlerted", None)
        state["notified"].pop("fetch", None)  # next outage gets a message right away
        changed = True

    # 4. Find new sightings.
    gap_ms = _setting(cfg, "REPEAT_GAP_MIN", 10) * 60_000
    watch = [s.strip().upper() for s in (cfg.get("WATCH") or "").split(",")]
    watch = [s for s in watch if s]
    to_call = []
    for s in slots:
        prev = state["seen"].get(s["key"])
        if prev is not None and s["seen"] <= prev:
            continue  # nothing new
        # Record even unwatched posts, so changing WATCH later doesn't ring for old news.
        state["seen"][s["key"]] = s["seen"]
        changed = True
        if s["slug"] not in state["seeded"]:
            continue  # first run for this visa type: record only
        if watch and s["loc"] not in watch:
            continue
        if now - state["lastCall"].get(s["key"], 0) < gap_ms:
            continue  # same burst, already called
        to_call.append(s)
    for slug in ok_slugs:
        if slug not in state["seeded"]:
            state["seeded"].append(slug)
            changed = True

    # 5. Call. If the call can't be placed, message the slot details instead.
    if to_call:
        text = alert_text(to_call)
        summary = slot_summary(to_call)
        try:
            sid = await place_call(cfg, http, text, log)
            for s in to_call:
                state["lastCall"][s["key"]] = now
            state["lastAlert"] = f"{stamp} {text}"
            state["pendingCalls"].append({"sid": sid, "at": now, "text": f"new slots: {summary}"})
        except Exception as e:  # noqa: BLE001
            state["lastError"] = f"{stamp} call failed: {e}"
            log(state["lastError"])
            await notify(f"couldn't call you about new slots: {summary}. Twilio said: {e}")
        changed = True

    # 6. Once a day: Twilio login still works and credit isn't running out.
    if now - state.get("lastTwilioCheck", 0) > TWILIO_CHECK_MS:
        state["lastTwilioCheck"] = now
        changed = True
        try:
            b = await _twilio_balance(cfg, http)
            if b:
                state["balance"] = f"{b['balance']:.2f} {b['currency']}"
                if b["balance"] < _setting(cfg, "LOW_BALANCE", 3):
                    await notify(
                        f"Twilio credit is low ({state['balance']}). Calls stop when it runs out. "
                        "Top up at console.twilio.com.",
                        "balance",
                        TWILIO_CHECK_MS,
                    )
        except Exception as e:  # noqa: BLE001
            state["lastError"] = f"{stamp} Twilio check failed: {e}"
            await notify(
                f"couldn't reach your Twilio account ({e}). Slot calls will fail until this is fixed. "
                f"If you changed your Twilio token, run {CLI} setup again.",
                "twilio",
                TWILIO_CHECK_MS,
            )

    state["lastRun"] = stamp
    if changed or now - parse_iso(state.get("lastSaved")) > HEARTBEAT_MS:
        state["lastSaved"] = stamp
        await kv.put("state", json.dumps(state, separators=(",", ":")))
    return {"ok": not errors, "errors": errors, "rows": len(slots), "called": [s["key"] for s in to_call]}


async def scheduled(cfg: dict, kv, http, *, now: int | None = None, log=print):
    """The cron entry point: one check, and a crash message at most once an hour."""
    try:
        return await run_check(cfg, kv, http, now=now, log=log)
    except Exception as e:  # noqa: BLE001
        log(f"crash: {traceback.format_exc()}")
        # At most once an hour (the run at minute 0), without relying on storage that may be the problem.
        minute = datetime.fromtimestamp((now_ms() if now is None else now) / 1000, timezone.utc).minute
        if minute == 0:
            try:
                await send_message(cfg, http, f"the watcher crashed: {e}. Run {CLI} logs to see more.", log)
            except Exception:  # noqa: BLE001
                pass
        return None
