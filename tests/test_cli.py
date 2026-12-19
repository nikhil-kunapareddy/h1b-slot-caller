"""CLI tests: no Cloudflare deploy, no real calls or messages.

Twilio, Telegram and Cloudflare only ever see fake credentials here, and checkvisaslots pages
come from tests/samples.py. HOME / XDG_CONFIG_HOME point at a temp dir, so a real saved
Cloudflare token is never read or written.

    python3 -m unittest tests.test_cli -v
"""

import base64
import contextlib
import email
import email.policy
import hashlib
import io
import json
import os
import re
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)  # so `python3 -I -m unittest tests.test_cli` works too

from slotwatch import cli  # noqa: E402
from slotwatch import cloudflare as cf  # noqa: E402
from slotwatch.core import CLI  # noqa: E402
from tests import samples  # noqa: E402

# Every environment variable the CLI reads; tests start with none of them set.
CLI_ENV = [
    "CLOUDFLARE_API_TOKEN",
    "CLOUDFLARE_ACCOUNT_ID",
    "TWILIO_SID",
    "TWILIO_TOKEN",
    "TWILIO_FROM",
    "TO_NUMBER",
    "NOTIFY",
    "TELEGRAM_TOKEN",
    "TELEGRAM_CHAT_ID",
    "NTFY_TOPIC",
    "VISA_TYPES",
    "WATCH",
    "REPEAT_GAP_MIN",
    "LOW_BALANCE",
    "WORKER_NAME",
]


class TempHome:
    """A throwaway HOME / XDG_CONFIG_HOME / APPDATA for one test class."""

    @classmethod
    def setUpClass(cls):
        cls.home = tempfile.mkdtemp(prefix="slotwatch-test-home-")
        cls.home_env = {
            "HOME": cls.home,
            "USERPROFILE": cls.home,
            "XDG_CONFIG_HOME": os.path.join(cls.home, ".config"),
            "APPDATA": os.path.join(cls.home, "AppData"),
        }

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.home, ignore_errors=True)


class CommandLineTests(TempHome, unittest.TestCase):
    """The CLI run as `python3 -m slotwatch ...`, without a terminal."""

    def run_cli(self, *args, **extra):
        env = {k: v for k, v in os.environ.items() if k not in CLI_ENV}
        env.update(self.home_env)
        env.update({"CLOUDFLARE_API_TOKEN": "", "TWILIO_SID": "", "TWILIO_TOKEN": ""})
        env["PYTHONPATH"] = ROOT + os.pathsep + env.get("PYTHONPATH", "")
        env["PYTHONIOENCODING"] = "utf-8"
        env.update(extra)
        return subprocess.run(
            [sys.executable, "-m", "slotwatch", *args],
            cwd=ROOT,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=120,
        )

    def test_help_prints_the_commands(self):
        r = self.run_cli("help")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertRegex(r.stdout, "test-message")
        self.assertIn(f"{CLI} setup", r.stdout)

    def test_setup_without_a_terminal_or_token_explains_what_to_set(self):
        r = self.run_cli("setup")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertRegex(r.stderr, "CLOUDFLARE_API_TOKEN")
        self.assertIn("✗", r.stderr)
        self.assertNotIn("Traceback", r.stderr)

    def test_setup_with_a_bad_cloudflare_token_says_so(self):
        r = self.run_cli("setup", CLOUDFLARE_API_TOKEN="not-a-real-token")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertRegex(r.stderr, "Cloudflare rejected")
        self.assertNotIn("Traceback", r.stderr)

    def test_status_before_setup_says_to_run_setup(self):
        try:
            with open(os.path.join(ROOT, "slotwatch.config.json"), encoding="utf-8") as f:
                deployed = json.load(f).get("deployed")
        except (OSError, ValueError):
            deployed = False
        if deployed:
            self.skipTest("this copy is set up (slotwatch.config.json says deployed)")
        r = self.run_cli("status")
        self.assertEqual(r.returncode, 1)
        self.assertRegex(r.stderr, re.escape(f"{CLI} setup"))


class InProcessTests(TempHome, unittest.TestCase):
    """The setup steps called directly, without a subprocess."""

    @contextlib.contextmanager
    def env(self, **vars_):
        clean = {k: v for k, v in os.environ.items() if k not in CLI_ENV}
        clean.update(self.home_env)
        clean.update(vars_)
        out = io.StringIO()
        with (
            mock.patch.dict(os.environ, clean, clear=True),
            mock.patch.object(cli, "TTY", False),
            mock.patch.object(cli, "YES", False),
            contextlib.redirect_stdout(out),
        ):
            yield out

    def rejects(self, fn, pattern):
        with self.assertRaises(cli.Abort) as cm:
            fn()
        self.assertRegex(str(cm.exception), pattern)

    def test_bad_twilio_sid_format_is_refused_before_any_request(self):
        with self.env(TWILIO_SID="ACnope"), mock.patch.object(cli, "http", side_effect=AssertionError("no request")):
            self.rejects(lambda: cli.connect_twilio({}), "AC followed by 32")

    def test_wrong_twilio_credentials_are_rejected_by_twilio(self):
        with self.env(TWILIO_SID="AC" + "0" * 32, TWILIO_TOKEN="0" * 32):
            self.rejects(lambda: cli.connect_twilio({}), "Twilio rejected")

    def test_messages_notify_none(self):
        with self.env(NOTIFY="none"):
            self.assertEqual(cli.choose_messages({}, None), {"notify": "none", "secrets": {}})

    def test_messages_notify_ntfy_with_a_topic(self):
        with self.env(NOTIFY="ntfy", NTFY_TOPIC="visa-test-topic"):
            self.assertEqual(
                cli.choose_messages({}, None), {"notify": "ntfy", "secrets": {"NTFY_TOPIC": "visa-test-topic"}}
            )

    def test_messages_fake_telegram_token_is_rejected_by_telegram(self):
        with self.env(NOTIFY="telegram", TELEGRAM_TOKEN="123456:" + "A" * 35):
            self.rejects(lambda: cli.choose_messages({}, None), "Telegram rejected")

    def test_messages_unknown_channel_is_refused(self):
        with self.env(NOTIFY="pager"):
            self.rejects(lambda: cli.choose_messages({}, None), "must be one of")

    def test_watch_settings_from_env_two_visa_types(self):
        with (
            self.env(VISA_TYPES="h-1b-regular,h-4-regular", WATCH="all", REPEAT_GAP_MIN="0"),
            mock.patch.object(cli, "http", samples.cli_http),
        ):
            self.assertEqual(
                cli.choose_watch({}), {"visaTypes": "h-1b-regular,h-4-regular", "watch": "", "repeatGap": 0}
            )

    def test_unknown_visa_type_is_refused_with_suggestions(self):
        with self.env(VISA_TYPES="h-9z-regular"), mock.patch.object(cli, "http", samples.cli_http):
            self.rejects(lambda: cli.choose_watch({}), r"isn't a visa type.*Did you mean: h-1b-regular")

    def test_no_terminal_and_no_yes_refuses_to_guess(self):
        with self.env():
            self.rejects(lambda: cli.confirm("Deploy now?"), "Add --yes")
        with self.env(), mock.patch.object(cli, "YES", True):
            self.assertTrue(cli.confirm("Delete it?", False))


class SavedTokenTests(TempHome, unittest.TestCase):
    def test_saved_token_lives_in_the_config_dir_and_only_you_can_read_it(self):
        with mock.patch.dict(os.environ, self.home_env):
            path = cli.token_file()
            self.assertEqual(
                str(path), os.path.join(self.home_env["XDG_CONFIG_HOME"], "h1b-slot-caller", "cloudflare-token")
            )
            self.assertEqual(cli.load_saved_token(), "")
            cli.save_token("tok-123")
            self.assertEqual(cli.load_saved_token(), "tok-123")
            if os.name == "posix":
                self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
            self.assertTrue(cli.delete_saved_token())
            self.assertFalse(path.exists())

    def test_without_xdg_config_home_it_uses_dot_config(self):
        env = dict(self.home_env)
        env.pop("XDG_CONFIG_HOME")
        with mock.patch.dict(os.environ, env, clear=False):
            os.environ.pop("XDG_CONFIG_HOME", None)
            if os.name != "nt":
                self.assertEqual(
                    str(cli.token_file()), os.path.join(self.home, ".config", "h1b-slot-caller", "cloudflare-token")
                )


class UploadTests(unittest.TestCase):
    """The upload is built offline and checked part by part."""

    CFG = {
        "workerName": "test-caller",
        "kvId": "0" * 32,
        "visaTypes": "h-1b-regular",
        "watch": 'HYDERABAD"\n',
        "repeatGap": 10,
        "notify": "sms",
        "lowBalance": 3,
    }
    SECRETS = {
        "TWILIO_SID": "AC" + "1" * 32,
        "TWILIO_TOKEN": 'tok"en\\with\nodd-chars',
        "TWILIO_FROM": "+16505550100",
        "TO_NUMBER": "+16505550123",
    }

    @classmethod
    def setUpClass(cls):
        # A copy of the three modules; a stand-in worker.py if the real one isn't there yet.
        cls.root = tempfile.mkdtemp(prefix="slotwatch-upload-")
        os.makedirs(os.path.join(cls.root, "slotwatch"))
        for name in ("slotwatch/__init__.py", "slotwatch/core.py"):
            shutil.copy(os.path.join(ROOT, name), os.path.join(cls.root, name))
        if os.path.exists(os.path.join(ROOT, "worker.py")):
            shutil.copy(os.path.join(ROOT, "worker.py"), os.path.join(cls.root, "worker.py"))
        else:
            with open(os.path.join(cls.root, "worker.py"), "w") as f:
                f.write("# stand-in for the real worker.py\n")

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.root, ignore_errors=True)

    def build(self, secrets):
        ctype, body = cf.build_upload(self.CFG, secrets, self.root)
        msg = email.message_from_bytes(
            f"Content-Type: {ctype}\r\nMIME-Version: 1.0\r\n\r\n".encode() + body, policy=email.policy.HTTP
        )
        self.assertTrue(msg.is_multipart())
        parts = {}
        for p in msg.iter_parts():
            name = p.get_param("name", header="content-disposition")
            parts[name] = (p, p.get_payload(decode=True))
        metadata = json.loads(parts.pop("metadata")[1])
        return ctype, body, metadata, parts

    def bindings(self, metadata, kind):
        return {b["name"]: b for b in metadata["bindings"] if b["type"] == kind}

    def test_main_module_and_all_three_python_modules(self):
        ctype, _, metadata, parts = self.build(self.SECRETS)
        self.assertTrue(ctype.startswith("multipart/form-data; boundary="))
        self.assertEqual(metadata["main_module"], "worker.py")
        self.assertEqual(set(parts), {"worker.py", "slotwatch/__init__.py", "slotwatch/core.py"})
        for name, (part, content) in parts.items():
            self.assertEqual(part.get_content_type(), "text/x-python", name)
            self.assertEqual(part.get_param("filename", header="content-disposition"), name)
            with open(os.path.join(self.root, *name.split("/")), "rb") as f:
                self.assertEqual(content, f.read(), name)
        self.assertEqual(parts["slotwatch/__init__.py"][1], b"")  # uploaded, and empty

    def test_python_workers_flag_and_one_compatibility_date(self):
        _, _, metadata, _ = self.build(None)
        self.assertEqual(metadata["compatibility_flags"], ["python_workers"])
        self.assertEqual(metadata["compatibility_date"], cf.COMPATIBILITY_DATE)
        self.assertRegex(cf.COMPATIBILITY_DATE, r"^\d{4}-\d{2}-\d{2}$")
        self.assertLessEqual(
            cf.COMPATIBILITY_DATE,
            cf.LAST_DATE_WITH_BUILTIN_SDK,
            "from 2026-04-21 the runtime expects a vendored `workers` SDK, and nothing is vendored",
        )

    def test_only_the_three_modules_and_string_bindings(self):
        _, body, metadata, parts = self.build(self.SECRETS)
        self.assertNotIn(b"__pycache__", body)
        self.assertEqual(len(parts), 3)
        for b in metadata["bindings"]:
            self.assertIn(b["type"], ("plain_text", "secret_text", "kv_namespace"), b)
            if b["type"] != "kv_namespace":
                self.assertIsInstance(b["text"], str, b)

    def test_kv_binding_and_plain_text_vars(self):
        _, _, metadata, _ = self.build(self.SECRETS)
        self.assertEqual(
            self.bindings(metadata, "kv_namespace"),
            {"STATE": {"name": "STATE", "type": "kv_namespace", "namespace_id": "0" * 32}},
        )
        plain = {k: b["text"] for k, b in self.bindings(metadata, "plain_text").items()}
        self.assertEqual(
            plain,
            {
                "VISA_TYPES": "h-1b-regular",
                "WATCH": "HYDERABAD",
                "REPEAT_GAP_MIN": "10",
                "NOTIFY": "sms",
                "LOW_BALANCE": "3",
            },
        )

    def test_values_are_sanitized_like_render_toml(self):
        self.assertEqual(cf.clean_value('HYDERABAD"\n'), "HYDERABAD")
        self.assertEqual(cf.clean_value('a"b\\c\r\nd'), "abcd")
        self.assertEqual(cf.clean_value(3.0), "3")
        self.assertEqual(cf.clean_value(2.5), "2.5")

    def test_secrets_go_as_secret_text_and_saved_ones_are_kept(self):
        _, body, metadata, _ = self.build(self.SECRETS)
        secret = {k: b["text"] for k, b in self.bindings(metadata, "secret_text").items()}
        self.assertEqual(secret, self.SECRETS)  # as typed: secrets are not sanitized
        self.assertIn("secret_text", metadata["keep_bindings"])
        for v in self.SECRETS.values():
            self.assertNotIn(v, json.dumps(self.bindings(metadata, "plain_text")))

    def test_redeploy_without_new_secrets_sends_none_and_keeps_the_old(self):
        _, _, metadata, _ = self.build(None)
        self.assertEqual(self.bindings(metadata, "secret_text"), {})
        self.assertEqual(metadata["keep_bindings"], ["secret_text", "secret_key"])

    def test_missing_module_is_reported(self):
        with tempfile.TemporaryDirectory() as empty, self.assertRaises(FileNotFoundError):
            cf.build_upload(self.CFG, None, empty)

    def test_deploy_errors_never_show_secrets(self):
        self.assertEqual(
            cli.redact("bad token tok123 for AC1", {"TWILIO_TOKEN": "tok123", "X": ""}), "bad token *** for AC1"
        )


class WebSocketTests(unittest.TestCase):
    """The tail's websocket client against a fake server on a local socket."""

    def server_frame(self, opcode, payload, fin=True):
        return cf.encode_frame(opcode, payload, fin=fin)  # servers don't mask

    def read_client_frame(self, sock):
        buf = bytearray()
        while True:
            f = cf.parse_frame(buf)
            if f:
                return f
            buf += sock.recv(65536)

    def pair(self):
        a, b = socket.socketpair()
        a.settimeout(5)
        b.settimeout(5)
        self.addCleanup(a.close)
        self.addCleanup(b.close)
        return cf.WebSocket(a), b

    def test_frames_round_trip_with_every_length_encoding(self):
        for n in (0, 5, 125, 126, 65535, 65536, 70000):
            payload = bytes(range(256)) * (n // 256) + bytes(range(n % 256))
            for key in (None, b"\x01\x02\x03\x04"):
                fin, op, data, used = cf.parse_frame(cf.encode_frame(cf.OP_BINARY, payload, mask_key=key))
                self.assertEqual((fin, op, data), (True, cf.OP_BINARY, payload))
        self.assertIsNone(cf.parse_frame(cf.encode_frame(cf.OP_TEXT, b"x" * 300)[:100]))

    def test_reads_fragmented_messages_answers_pings_and_closes(self):
        ws, server = self.pair()
        big = json.dumps({"logs": ["x" * 70000]}).encode()
        data = (
            self.server_frame(cf.OP_TEXT, b'{"a":', fin=False)
            + self.server_frame(cf.OP_PING, b"hi")  # control frame between fragments
            + self.server_frame(cf.OP_CONT, b"1}", fin=True)
            + self.server_frame(cf.OP_TEXT, big)  # 64-bit length
        )
        writer = threading.Thread(target=server.sendall, args=(data,), daemon=True)
        writer.start()
        self.assertEqual(ws.recv(), ("text", '{"a":1}'))
        fin, op, payload, _ = self.read_client_frame(server)
        self.assertEqual((op, payload), (cf.OP_PONG, b"hi"))
        self.assertEqual(ws.recv(), ("text", big.decode()))
        writer.join(5)
        ws.send_text('{"debug": false}')
        raw = server.recv(65536)
        self.assertTrue(raw[1] & 0x80, "client frames must be masked")
        self.assertEqual(cf.parse_frame(raw)[2], b'{"debug": false}')
        server.sendall(self.server_frame(cf.OP_CLOSE, struct.pack("!H", 1000)))
        self.assertEqual(ws.recv(), ("close", 1000))
        self.assertEqual(self.read_client_frame(server)[1], cf.OP_CLOSE)

    def fake_server(self, handle):
        """A websocket server on 127.0.0.1 for one connection: `handle(conn, request_text)` after the handshake."""
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        self.addCleanup(listener.close)

        def serve():
            conn, _ = listener.accept()
            with conn:
                conn.settimeout(5)
                req = b""
                while b"\r\n\r\n" not in req:
                    req += conn.recv(4096)
                text = req.decode()
                key = re.search(r"Sec-WebSocket-Key: (\S+)", text).group(1)
                accept = base64.b64encode(hashlib.sha1((key + cf.WS_GUID).encode()).digest()).decode()
                conn.sendall(
                    (
                        "HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                        f"Sec-WebSocket-Accept: {accept}\r\nSec-WebSocket-Protocol: trace-v1\r\n\r\n"
                    ).encode()
                )
                handle(conn, text)

        t = threading.Thread(target=serve, daemon=True)
        t.start()
        return f"ws://127.0.0.1:{listener.getsockname()[1]}", t

    def test_handshake_sends_the_trace_protocol(self):
        seen = {}

        def handle(conn, request):
            seen["request"] = request
            conn.sendall(cf.encode_frame(cf.OP_TEXT, b'{"outcome":"ok"}'))
            seen["first"] = self.read_client_frame(conn)

        base, t = self.fake_server(handle)
        ws = cf.WebSocket.connect(f"{base}/tail/abc?x=1", "trace-v1", {"User-Agent": "test"}, timeout=5)
        self.assertEqual(ws.recv(), ("text", '{"outcome":"ok"}'))
        ws.send_text('{"debug":false}')
        t.join(5)
        ws.close()
        self.assertIn("GET /tail/abc?x=1 HTTP/1.1", seen["request"])
        self.assertIn("Sec-WebSocket-Protocol: trace-v1", seen["request"])
        self.assertEqual(seen["first"][2], b'{"debug":false}')

    def test_a_tail_session_streams_events_and_deletes_the_tail(self):
        seen = {}
        event = {"outcome": "ok", "event": {"cron": "* * * * *", "scheduledTime": 0}, "cpuTime": 4}

        def handle(conn, _request):
            seen["hello"] = json.loads(self.read_client_frame(conn)[2])
            conn.sendall(cf.encode_frame(cf.OP_TEXT, json.dumps(event).encode()))
            conn.sendall(cf.encode_frame(cf.OP_CLOSE, struct.pack("!H", 1000)))
            seen["bye"] = self.read_client_frame(conn)[1]

        base, t = self.fake_server(handle)
        client = mock.Mock()
        client.create_tail.return_value = {"id": "tail-1", "url": f"{base}/t", "expires_at": "2030-01-01T00:00:00Z"}
        tail = cf.Tail(client, "test-caller")
        tail.open()
        self.assertEqual(list(tail.events()), [event])
        tail.close()
        t.join(5)
        client.create_tail.assert_called_once_with("test-caller")
        client.delete_tail.assert_called_once_with("test-caller", "tail-1")
        self.assertEqual(seen["hello"], {"debug": False})
        self.assertEqual(seen["bye"], cf.OP_CLOSE)
        tail.close()  # twice is fine
        client.delete_tail.assert_called_once()


class CloudflareTokenTests(TempHome, unittest.TestCase):
    """Decision 1: API token only. $CLOUDFLARE_API_TOKEN wins; a pasted token can be saved."""

    ACCOUNT = {"id": "a" * 32, "name": "My account"}

    @contextlib.contextmanager
    def env(self, good=("good",), tty=False, hidden=(), lines=(), **vars_):
        clean = {k: v for k, v in os.environ.items() if k not in CLI_ENV}
        clean.update(self.home_env)
        clean.update(vars_)
        who = {"email": "me@example.com", "accounts": [self.ACCOUNT]}
        out = io.StringIO()
        with (
            mock.patch.dict(os.environ, clean, clear=True),
            mock.patch.object(cli, "TTY", tty),
            mock.patch.object(cli, "YES", False),
            mock.patch.object(cli, "whoami", side_effect=lambda t: who if t in good else None),
            mock.patch.object(cli, "read_hidden", side_effect=list(hidden)),
            mock.patch.object(cli, "read_line", side_effect=list(lines)),
            contextlib.redirect_stdout(out),
        ):
            yield out

    def tearDown(self):
        with mock.patch.dict(os.environ, self.home_env):
            cli.delete_saved_token()

    def test_env_token_wins_over_the_saved_one(self):
        with self.env(good=("env-tok", "saved-tok"), CLOUDFLARE_API_TOKEN="env-tok"):
            cli.save_token("saved-tok")
            c = cli.connect_cloudflare({}, quiet=True)
        self.assertEqual((c.token, c.account_id), ("env-tok", "a" * 32))

    def test_saved_token_is_used_without_asking(self):
        with self.env(good=("saved-tok",)):
            cli.save_token("saved-tok")
            c = cli.connect_cloudflare({}, quiet=True)
        self.assertEqual(c.token, "saved-tok")

    def test_pasted_token_is_saved_when_you_say_yes(self):
        with self.env(tty=True, hidden=["bad", "good"], lines=[""]) as out:
            c = cli.connect_cloudflare({})
            saved = cli.load_saved_token()
            path = cli.token_file()
        self.assertEqual((c.token, saved), ("good", "good"))
        self.assertIn("Cloudflare rejected that token", out.getvalue())
        self.assertIn("Connected to Cloudflare as me@example.com", out.getvalue())
        if os.name == "posix":
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)

    def test_rejected_saved_token_says_so_and_asks_again(self):
        with self.env(tty=True, hidden=["good"], lines=["n"]) as out:
            cli.save_token("expired")
            c = cli.connect_cloudflare({}, quiet=True)
            saved = cli.load_saved_token()
        self.assertEqual(c.token, "good")
        self.assertIn("rejected the token saved on this computer", out.getvalue())
        self.assertEqual(saved, "")  # not saved, and the rejected one is gone

    def test_rejected_saved_token_without_a_terminal_explains_what_to_set(self):
        with self.env():
            cli.save_token("expired")
            with self.assertRaises(cli.Abort) as cm:
                cli.connect_cloudflare({}, quiet=True)
        self.assertIn("CLOUDFLARE_API_TOKEN", str(cm.exception))

    def test_odd_characters_are_never_sent(self):
        self.assertFalse(cf.Client("bad token\n").verify_token())


class SetupFlowTests(TempHome, unittest.TestCase):
    """`setup --yes` from start to finish with every outside service faked (nothing leaves this computer)."""

    def test_setup_yes_deploys_with_secrets_then_redeploy_keeps_them(self):
        cfg_file = os.path.join(self.home, "slotwatch.config.json")
        who = {"email": None, "accounts": [{"id": "b" * 32, "name": "Acct"}]}
        twilio = {
            ".json": {"status": 200, "body": {"status": "active", "type": "Full", "friendly_name": "Me"}},
            "/IncomingPhoneNumbers.json?PageSize=100": {
                "status": 200,
                "body": {
                    "incoming_phone_numbers": [
                        {"phone_number": "+16505550100", "capabilities": {"voice": True, "sms": True}}
                    ]
                },
            },
        }
        uploads = []
        env = {k: v for k, v in os.environ.items() if k not in CLI_ENV}
        env.update(self.home_env)
        env.update(
            CLOUDFLARE_API_TOKEN="tok",
            TWILIO_SID="AC" + "2" * 32,
            TWILIO_TOKEN="twilio-secret",
            TO_NUMBER="+1 (650) 555-0123",
            NOTIFY="ntfy",
            NTFY_TOPIC="visa-topic",
        )
        patches = [
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch.object(cli, "TTY", False),
            mock.patch.object(cli, "YES", True),
            mock.patch.object(cli, "CONFIG_FILE", __import__("pathlib").Path(cfg_file)),
            mock.patch.object(cli, "whoami", return_value=who),
            mock.patch.object(cli, "twilio_get", side_effect=lambda sid, tok, path: twilio[path]),
            mock.patch.object(
                cli, "choose_watch", return_value={"visaTypes": "h-1b-regular", "watch": "", "repeatGap": 10}
            ),
            mock.patch.object(cli, "request_test"),
            mock.patch.object(cf.Client, "kv_list", return_value=[]),
            mock.patch.object(cf.Client, "kv_create", return_value="c" * 32),
            mock.patch.object(
                cf.Client, "upload_script", side_effect=lambda name, ctype, body: uploads.append((name, ctype, body))
            ),
            mock.patch.object(cf.Client, "set_schedules"),
            mock.patch.object(cf.Client, "set_workers_dev"),
        ]
        with contextlib.ExitStack() as stack:
            for p_ in patches:
                stack.enter_context(p_)
            stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
            if not os.path.exists(os.path.join(ROOT, "worker.py")):
                self.skipTest("worker.py isn't written yet")
            cli.setup()
            schedules, workers_dev = cf.Client.set_schedules, cf.Client.set_workers_dev
            with open(cfg_file, encoding="utf-8") as f:
                saved = json.load(f)
            # Second run: keep the saved Twilio details and channel, no new secrets.
            for k in ("TWILIO_SID", "TWILIO_TOKEN", "NOTIFY", "NTFY_TOPIC"):
                os.environ.pop(k)
            cli.setup()

        self.assertEqual(saved["accountId"], "b" * 32)
        self.assertEqual(saved["kvId"], "c" * 32)
        self.assertEqual(saved["toNumber"], "+16505550123")
        self.assertEqual((saved["notify"], saved["deployed"], saved["lowBalance"]), ("ntfy", True, 3))
        self.assertNotIn("twilio-secret", json.dumps(saved))  # secrets never go in the config file
        schedules.assert_called_with("h1b-slot-caller", ["* * * * *"])
        workers_dev.assert_called_with("h1b-slot-caller", enabled=False)

        def secrets_in(upload):
            _, ctype, body = upload
            msg = email.message_from_bytes(f"Content-Type: {ctype}\r\n\r\n".encode() + body, policy=email.policy.HTTP)
            meta = next(
                json.loads(p_.get_payload(decode=True))
                for p_ in msg.iter_parts()
                if p_.get_param("name", header="content-disposition") == "metadata"
            )
            return {b["name"]: b["text"] for b in meta["bindings"] if b["type"] == "secret_text"}

        self.assertEqual(
            secrets_in(uploads[0]),
            {
                "TWILIO_SID": "AC" + "2" * 32,
                "TWILIO_TOKEN": "twilio-secret",
                "TWILIO_FROM": "+16505550100",
                "TO_NUMBER": "+16505550123",
                "NTFY_TOPIC": "visa-topic",
            },
        )
        self.assertEqual(secrets_in(uploads[1]), {})  # redeploy: keep_bindings keeps the saved ones


class TailPrintingTests(unittest.TestCase):
    def test_a_cron_run_prints_time_outcome_logs_and_exceptions(self):
        ev = {
            "outcome": "exception",
            "eventTimestamp": 1893499200000,
            "event": {"cron": "* * * * *", "scheduledTime": 1893499200000},
            "logs": [
                {"level": "log", "message": ["called: Visa slot alert"]},
                {"level": "error", "message": [{"a": 1}]},
            ],
            "exceptions": [{"name": "PythonError", "message": "boom\x1b[31m"}],
        }
        with mock.patch.object(sys, "stdout", io.StringIO()):  # not a terminal: no colors
            lines = cli.format_tail_event(ev)
        self.assertRegex(lines[0], r'^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}  cron "\* \* \* \* \*" - Exception Thrown$')
        self.assertEqual(lines[1], "  (log) called: Visa slot alert")
        self.assertEqual(lines[2], '  (error) {"a": 1}')
        self.assertEqual(lines[3], "  PythonError: boom\\u001b[31m")  # terminal controls are escaped

    def test_cpu_time_is_shown_when_the_event_has_it(self):
        base = {"outcome": "ok", "event": {"cron": "* * * * *", "scheduledTime": 1893499200000}}
        with mock.patch.object(sys, "stdout", io.StringIO()):
            plain = cli.format_tail_event(base)[0]
            timed = cli.format_tail_event({**base, "cpuTime": 3, "wallTime": 412})[0]
            slow = cli.format_tail_event({**base, "cpuTime": 12})[0]
        self.assertTrue(plain.endswith(" - Ok"), plain)
        self.assertTrue(timed.endswith(" - Ok · CPU 3 ms, wall 412 ms"), timed)
        self.assertTrue(slow.endswith(" - Ok · CPU 12 ms (free plan limit: 10 ms)"), slow)


if __name__ == "__main__":
    unittest.main()
