"""Local tests for the watcher logic: no Cloudflare deploy, no real calls or messages.

Reads the live checkvisaslots pages once, then replays them through run_check with a
fake KV store and DRY_RUN, so Twilio and the message channels are never contacted.

Run from the repo root:  python3 -m unittest discover tests -v
"""

from __future__ import annotations

import json
import os
import re
import sys
import unittest
import urllib.request
from datetime import datetime, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from slotwatch.core import (  # noqa: E402
    USER_AGENT,
    alert_text,
    page_url,
    parse_slots,
    run_check,
    scheduled,
    slot_summary,
    speech_safe,
)

MIN = 60_000
T0 = int(datetime(2030, 1, 1, 12, 0, 0, tzinfo=timezone.utc).timestamp() * 1000)
BROKEN = {"h-1b-regular": "<html>new layout</html>"}

LIVE = ""
LIVE_H4 = ""
SLOTS: list = []
TARGET: dict = {}


def _get(slug: str) -> str:
    req = urllib.request.Request(page_url(slug), headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=30) as r:
        assert r.status == 200, f"{slug} page should load"
        return r.read().decode("utf-8")


def setUpModule():
    global LIVE, LIVE_H4, SLOTS, TARGET
    LIVE = _get("h-1b-regular")
    LIVE_H4 = _get("h-4-regular")
    SLOTS = parse_slots(LIVE)
    TARGET = next((s for s in SLOTS if s["loc"] == "HYDERABAD VAC"), SLOTS[0])


def bump(html: str, loc: str, new_seen: str) -> str:
    """Copy of a page where `loc` has a newer sighting."""
    pattern = r'(\{\\"visa_location\\":\\"' + re.escape(loc) + r'\\"[^}]*?\\"createdon\\":\\")[^\\]+'
    return re.sub(pattern, lambda m: m.group(1) + new_seen, html, count=1)


def H(html: str) -> dict:
    return {"h-1b-regular": html}


class FakeKV:
    def __init__(self):
        self.data: dict = {}
        self.writes = 0

    async def get(self, key):
        return self.data.get(key)

    async def put(self, key, value):
        self.writes += 1
        self.data[key] = value

    async def delete(self, key):
        self.data.pop(key, None)


async def no_network(*_args, **_kwargs):
    raise AssertionError("tests must not touch the network from run_check")


class Fake:
    """A watcher with fake storage that records would-be calls and messages."""

    def __init__(self, **extra):
        self.cfg = {"DRY_RUN": "1", "REPEAT_GAP_MIN": "10", "NOTIFY": "sms", **extra}
        self.kv = FakeKV()
        self.calls: list = []
        self.messages: list = []
        self.lines: list = []

    def log(self, m: str):
        self.lines.append(m)
        if m.startswith("[dry-run] would call"):
            self.calls.append(m)
        if m.startswith("[dry-run] would message"):
            self.messages.append(m)

    def state(self) -> dict:
        return json.loads(self.kv.data["state"])

    async def run(self, pages, now, log=None):
        return await run_check(self.cfg, self.kv, no_network, pages=pages, now=now, log=log or self.log)


class SlotCalls(unittest.IsolatedAsyncioTestCase):
    def test_parser_reads_live_h1b_page(self):
        print("\n     ", " | ".join(f"{s['loc']}={s['seen']}" for s in SLOTS))
        self.assertGreaterEqual(len(SLOTS), 1)
        self.assertTrue(all("H-1B" in s["type"] for s in SLOTS))

    async def test_first_run_unchanged_new_repeat_and_after_gap(self):
        f = Fake()
        await f.run(H(LIVE), T0)
        self.assertEqual(len(f.calls), 0, "first run records state and does not call")
        await f.run(H(LIVE), T0 + 2 * MIN)
        self.assertEqual(len(f.calls), 0, "unchanged page does not call")

        p = bump(LIVE, TARGET["loc"], "2030-01-01 12:03:00")
        self.assertNotEqual(p, LIVE)
        r = await f.run(H(p), T0 + 4 * MIN)
        self.assertEqual(r["called"], [f"h-1b-regular|{TARGET['loc']}"])
        self.assertEqual(len(f.calls), 1, "new sighting calls once")
        print("\n     ", f.calls[0])

        await f.run(H(bump(LIVE, TARGET["loc"], "2030-01-01 12:07:00")), T0 + 8 * MIN)
        self.assertEqual(len(f.calls), 1, "repeat report inside the gap does not call again")
        await f.run(H(bump(LIVE, TARGET["loc"], "2030-01-01 12:20:00")), T0 + 22 * MIN)
        self.assertEqual(len(f.calls), 2, "report after the gap calls again")

    async def test_repeat_gap_zero_calls_on_every_report(self):
        f = Fake(REPEAT_GAP_MIN="0")
        await f.run(H(LIVE), T0)
        await f.run(H(bump(LIVE, TARGET["loc"], "2030-01-01 12:01:00")), T0 + 2 * MIN)
        await f.run(H(bump(LIVE, TARGET["loc"], "2030-01-01 12:03:00")), T0 + 4 * MIN)
        self.assertEqual(len(f.calls), 2)

    async def test_watch_filter_records_but_does_not_call(self):
        other = next((s for s in SLOTS if s["loc"] != TARGET["loc"]), None)
        f = Fake(WATCH=other["loc"] if other else "NOWHERE")
        await f.run(H(LIVE), T0)
        await f.run(H(bump(LIVE, TARGET["loc"], "2030-01-01 12:01:00")), T0 + 2 * MIN)
        self.assertEqual(len(f.calls), 0)
        self.assertEqual(f.state()["seen"][f"h-1b-regular|{TARGET['loc']}"], "2030-01-01 12:01:00")

    async def test_adding_h4_later_does_not_ring_for_old_rows(self):
        f = Fake()
        await f.run(H(LIVE), T0)
        f.cfg["VISA_TYPES"] = "h-1b-regular,h-4-regular"
        await f.run({"h-1b-regular": LIVE, "h-4-regular": LIVE_H4}, T0 + 2 * MIN)
        self.assertEqual(len(f.calls), 0)
        h4 = parse_slots(LIVE_H4)[0]
        await f.run(
            {"h-1b-regular": LIVE, "h-4-regular": bump(LIVE_H4, h4["loc"], "2030-01-01 12:05:00")}, T0 + 4 * MIN
        )
        self.assertEqual(len(f.calls), 1)
        self.assertRegex(f.calls[0], r"H 4")

    async def test_heartbeat_quiet_runs_save_at_most_every_30_min(self):
        f = Fake()
        for i in range(30):  # 1 hour
            await f.run(H(LIVE), T0 + i * 2 * MIN)
        self.assertLessEqual(f.kv.writes, 3, f"expected <=3 writes in an hour, got {f.kv.writes}")


class ErrorMessages(unittest.IsolatedAsyncioTestCase):
    async def test_site_unreadable_one_message_after_3_failures(self):
        f = Fake()
        await f.run(H(LIVE), T0)
        for i in (1, 2):
            await f.run(BROKEN, T0 + i * 2 * MIN)
        self.assertEqual(len(f.messages), 0, "2 failures is a blip, no message")
        await f.run(BROKEN, T0 + 6 * MIN)
        self.assertEqual(len(f.messages), 1)
        self.assertRegex(f.messages[0], r"can't read checkvisaslots for 4 min")
        print("\n     ", f.messages[0])
        for i in range(4, 100):  # ~3 h
            await f.run(BROKEN, T0 + i * 2 * MIN)
        self.assertEqual(len(f.messages), 1)
        self.assertEqual(len(f.calls), 0, "with a message channel, no 'broken' call")

    async def test_still_broken_after_6_hours_one_reminder(self):
        f = Fake()
        for i in range(191):  # 6h20m
            await f.run(BROKEN, T0 + i * 2 * MIN)
        self.assertEqual(len(f.messages), 2)

    async def test_recovery_then_next_outage_alerts_right_away(self):
        f = Fake()
        await f.run(H(LIVE), T0)
        for i in (1, 2, 3):
            await f.run(BROKEN, T0 + i * 2 * MIN)
        await f.run(H(LIVE), T0 + 8 * MIN)
        self.assertEqual(len(f.messages), 2)
        self.assertRegex(f.messages[1], r"working again")
        for i in (5, 6, 7):
            await f.run(BROKEN, T0 + i * 2 * MIN)
        self.assertEqual(len(f.messages), 3)

    async def test_one_failed_check_then_recovery_no_messages(self):
        f = Fake()
        await f.run(H(LIVE), T0)
        await f.run(BROKEN, T0 + 2 * MIN)
        await f.run(H(LIVE), T0 + 4 * MIN)
        self.assertEqual(len(f.messages), 0)

    async def test_notify_none_falls_back_to_one_broken_call_a_day(self):
        f = Fake(NOTIFY="none")
        for i in range(20):
            await f.run(BROKEN, T0 + i * 2 * MIN)
        self.assertEqual(len(f.calls), 1)
        self.assertRegex(f.calls[0], r"can't read the slot website")

    async def test_channel_down_falls_back_to_broken_call_and_records_why(self):
        f = Fake(DRY_MESSAGE_FAIL="Telegram HTTP 401")
        for i in range(5):
            await f.run(BROKEN, T0 + i * 2 * MIN)
        self.assertEqual(len(f.calls), 1)
        self.assertRegex(f.state()["lastNotifyError"], r"Telegram HTTP 401")

    async def test_channel_down_retries_every_30_min_not_every_run(self):
        f = Fake(DRY_MESSAGE_FAIL="Telegram HTTP 401")
        attempts = 0

        def log(m):
            nonlocal attempts
            if m.startswith("message failed"):
                attempts += 1
            else:
                f.log(m)

        for i in range(33):  # ~64 min
            await f.run(BROKEN, T0 + i * 2 * MIN, log=log)
        self.assertTrue(2 <= attempts <= 4, f"expected 2-4 attempts in an hour, got {attempts}")

    async def test_call_cant_be_placed_details_arrive_by_message(self):
        f = Fake(DRY_CALL_FAIL="Twilio HTTP 401: Authenticate (code 20003)")
        await f.run(H(LIVE), T0)
        await f.run(H(bump(LIVE, TARGET["loc"], "2030-01-01 12:01:00")), T0 + 2 * MIN)
        self.assertEqual(len(f.messages), 1)
        self.assertRegex(f.messages[0], rf"couldn't call you about new slots: .*{re.escape(TARGET['loc'])}.*code 20003")
        print("\n     ", f.messages[0])

    async def test_call_not_picked_up_message_on_next_run(self):
        f = Fake(DRY_CALL_STATUS="no-answer")
        await f.run(H(LIVE), T0)
        await f.run(H(bump(LIVE, TARGET["loc"], "2030-01-01 12:01:00")), T0 + 2 * MIN)
        self.assertEqual(len(f.messages), 0)
        await f.run(H(LIVE), T0 + 4 * MIN)
        self.assertEqual(len(f.messages), 1)
        self.assertRegex(f.messages[0], rf"didn't connect \(no answer\).*{re.escape(TARGET['loc'])}")
        await f.run(H(LIVE), T0 + 6 * MIN)
        self.assertEqual(len(f.messages), 1, "only once per call")

    async def test_answered_call_no_message(self):
        f = Fake(DRY_CALL_STATUS="completed")
        await f.run(H(LIVE), T0)
        await f.run(H(bump(LIVE, TARGET["loc"], "2030-01-01 12:01:00")), T0 + 2 * MIN)
        await f.run(H(LIVE), T0 + 4 * MIN)
        self.assertEqual(len(f.messages), 0)
        self.assertEqual(len(f.state()["pendingCalls"]), 0)

    async def test_low_twilio_credit_one_message_a_day(self):
        f = Fake(DRY_BALANCE="1.50")
        for i in range(30):
            await f.run(H(LIVE), T0 + i * 2 * MIN)
        self.assertEqual(len(f.messages), 1)
        self.assertRegex(f.messages[0], r"credit is low \(1\.50 USD\)")
        await f.run(H(LIVE), T0 + 25 * 3600_000)
        self.assertEqual(len(f.messages), 2)

    async def test_healthy_credit_no_message(self):
        f = Fake(DRY_BALANCE="12.00")
        await f.run(H(LIVE), T0)
        self.assertEqual(len(f.messages), 0)
        self.assertEqual(f.state()["balance"], "12.00 USD")

    async def test_test_request_rings_and_messages_once(self):
        f = Fake()
        await f.kv.put("test", json.dumps({"id": "abc-123", "call": True, "message": True}))
        await f.run(H(LIVE), T0)
        self.assertEqual(len(f.calls), 1)
        self.assertEqual(len(f.messages), 1)
        self.assertNotIn("test", f.kv.data)
        t = f.state()["lastTest"]
        self.assertEqual([t["id"], t["call"]["ok"], t["message"]["ok"]], ["abc-123", True, True])

    async def test_saved_state_carries_over_a_redeploy(self):
        """A KV state saved by an earlier deploy keeps working: no re-seeding, no old-news calls."""
        saved_state = {
            "seen": {f"h-1b-regular|{s['loc']}": s["seen"] for s in SLOTS},
            "lastCall": {},
            "seeded": ["h-1b-regular"],
            "notified": {},
            "pendingCalls": [],
            "lastRun": "2029-12-31T23:58:00.000Z",
            "lastSaved": "2029-12-31T23:58:00.000Z",
            "lastTwilioCheck": T0 - 3600_000,
        }
        f = Fake()
        await f.kv.put("state", json.dumps(saved_state))
        await f.run(H(LIVE), T0)
        self.assertEqual(len(f.calls), 0)
        await f.run(H(bump(LIVE, TARGET["loc"], "2030-01-01 12:01:00")), T0 + 2 * MIN)
        self.assertEqual(len(f.calls), 1)
        self.assertEqual(f.state()["lastRun"], "2030-01-01T12:02:00.000Z")

    async def test_crash_sends_a_message_only_at_the_top_of_the_hour(self):
        class BadKV(FakeKV):
            async def get(self, key):
                raise RuntimeError("KV is down")

        for minute, expected in ((0, 1), (1, 0), (30, 0)):
            f = Fake()
            await scheduled(f.cfg, BadKV(), no_network, now=T0 + minute * MIN, log=f.log)
            self.assertEqual(len(f.messages), expected, f"minute {minute}")
            self.assertTrue(any(line.startswith("crash:") for line in f.lines))


class Words(unittest.TestCase):
    def test_empty_table_is_not_an_error(self):
        self.assertEqual(parse_slots('x {\\"slots\\":[]} y'), [])

    def test_changed_layout_is_an_error(self):
        with self.assertRaisesRegex(ValueError, "layout may have changed"):
            parse_slots("<html>new layout</html>")

    def test_page_text_cannot_inject_markup_into_the_call(self):
        text = speech_safe(alert_text([{"loc": "X</Say><Dial>1", "type": "H-1B<", "dates": 1}]))
        self.assertNotRegex(text, r"[<>&]")

    def test_message_summary_lists_interview_slots_first(self):
        self.assertEqual(
            slot_summary(
                [
                    {"loc": "CHENNAI VAC", "type": "H-1B (Regular)", "dates": 3},
                    {"loc": "CHENNAI", "type": "H-1B (Regular)", "dates": 1},
                ]
            ),
            "H-1B (Regular) CHENNAI: 1 date; H-1B (Regular) CHENNAI VAC: 3 dates",
        )

    def test_spoken_words(self):
        self.assertEqual(
            alert_text(
                [
                    {"loc": "HYDERABAD VAC", "type": "H-1B (Regular)", "dates": 8},
                    {"loc": "NEW DELHI", "type": "B1/B2 (Dropbox)", "dates": 1},
                ]
            ),
            "Visa slot alert. B1 B2 dropbox, New Delhi consulate interview, 1 date. "
            "H 1B, Hyderabad biometrics, 8 dates. Open the visa portal now.",
        )


if __name__ == "__main__":
    unittest.main()
