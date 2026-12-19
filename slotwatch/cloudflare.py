"""A small Cloudflare REST API client for the CLI (standard library only).

Covers what `python3 -m slotwatch` needs: token check, accounts, KV namespaces and values,
Python Worker upload, cron schedule, workers.dev switch, delete, and live logs (a tail plus
a minimal websocket client).

Nothing in this module prints or prompts; the CLI turns the exceptions into friendly errors.
"""

from __future__ import annotations

import base64
import hashlib
import http.client
import json
import os
import re
import socket
import ssl
import struct
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

API = "https://api.cloudflare.com/client/v4"
USER_AGENT = "slotwatch-cli (python urllib)"

# Python Workers need the python_workers flag. The compatibility date picks the runtime
# behaviour and the Pyodide/Python version, so it lives in one place. Change it here only.
#
# Keep it at 2026-04-20 or earlier: from 2026-04-21 (workerd's enable_python_external_sdk
# default) the runtime stops shipping the `workers` module and expects it vendored, and this
# upload vendors nothing (worker.py imports `workers`).
COMPATIBILITY_DATE = "2026-04-20"
LAST_DATE_WITH_BUILTIN_SDK = "2026-04-20"
COMPATIBILITY_FLAGS = ["python_workers"]  # exactly this; no other flags
CRON = "* * * * *"  # every minute, 24/7: the shortest interval Cloudflare Cron Triggers allow
MAIN_MODULE = "worker.py"
MODULES = (MAIN_MODULE, "slotwatch/__init__.py", "slotwatch/core.py")  # paths relative to the repo root
PYTHON_MODULE_TYPE = "text/x-python"
KEEP_BINDINGS = ["secret_text", "secret_key"]  # keep secrets saved on an earlier deploy
VAR_NAMES = ("VISA_TYPES", "WATCH", "REPEAT_GAP_MIN", "NOTIFY", "LOW_BALANCE")
SUBDOMAIN_API_DATE = "2025-08-01"  # API version header for the workers.dev switch
TAIL_PROTOCOL = "trace-v1"


class ApiError(Exception):
    """Cloudflare answered, but not with success."""

    def __init__(self, method: str, path: str, status: int, errors=None, messages=None, text: str = ""):
        self.method = method
        self.path = path
        self.status = status
        self.errors = [e for e in (errors or []) if isinstance(e, dict)]
        self.messages = messages or []
        self.code = self.errors[0].get("code") if self.errors else None
        notes = [_render_error(e) for e in self.errors]
        notes += [m if isinstance(m, str) else str(m.get("message", m)) for m in self.messages if m]
        if not notes and text:
            notes.append(text.strip()[:300])
        self.detail = "\n".join(notes) or f"HTTP {status}"
        super().__init__(f"{self.detail} (HTTP {status} from {method} {path})")


class Unreachable(Exception):
    """No answer from Cloudflare: network, DNS, TLS or timeout."""


def _render_error(err: dict, level: int = 0) -> str:
    """\"message [code: 1234]\" plus the error chain, one level per line."""
    msg = str(err.get("message", ""))
    if err.get("code"):
        msg += f" [code: {err['code']}]"
    for e in err.get("error_chain") or []:
        if isinstance(e, dict):
            msg += "\n" + "  " * level + "- " + _render_error(e, level + 1)
    return msg


def describe_network_error(e: BaseException) -> str:
    reason = getattr(e, "reason", None) or e
    text = str(reason) or type(reason).__name__
    if isinstance(reason, ssl.SSLCertVerificationError) or "CERTIFICATE_VERIFY_FAILED" in text:
        text += (
            ". Python can't check HTTPS certificates. On a Mac with Python from python.org, run"
            ' "Install Certificates.command" in your Python folder (Applications → Python 3.x), then try again'
        )
    return text


def looks_like_token(token: str) -> bool:
    """API tokens are printable ASCII with no spaces."""
    return bool(re.fullmatch(r"[\x21-\x7e]{1,512}", token or ""))


def _q(s: str) -> str:
    return urllib.parse.quote(str(s), safe="")


class Client:
    """Talks to the Cloudflare API with one API token. `account_id` is needed for everything but whoami."""

    def __init__(self, token: str, account_id: str | None = None, timeout: float = 60):
        self.token = token
        self.account_id = account_id
        self.timeout = timeout

    # ---------- plumbing ----------
    def _send(self, method: str, path: str, *, query=None, body: bytes | None = None, headers=None):
        url = API + path + (f"?{urllib.parse.urlencode(query)}" if query else "")
        h = {"Authorization": f"Bearer {self.token}", "User-Agent": USER_AGENT, "Accept": "application/json"}
        h.update(headers or {})
        req = urllib.request.Request(url, data=body, method=method, headers=h)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            try:
                data = e.read()
            except OSError:
                data = b""
            return e.code, data
        except (urllib.error.URLError, OSError, ValueError, http.client.HTTPException) as e:
            text = describe_network_error(e)
            raise Unreachable(text.replace(self.token, "***") if self.token else text) from None

    def request(
        self, method: str, path: str, *, query=None, json_body=None, body=None, content_type=None, headers=None
    ):
        """One API call. Returns the envelope's `result`; raises ApiError or Unreachable."""
        h = dict(headers or {})
        if json_body is not None:
            body = json.dumps(json_body).encode()
            h["Content-Type"] = "application/json"
        elif content_type:
            h["Content-Type"] = content_type
        status, data = self._send(method, path, query=query, body=body, headers=h)
        text = data.decode("utf-8", "replace")
        try:
            env = json.loads(text) if text.strip() else {}
        except ValueError:
            env = None
        if not isinstance(env, dict):
            raise ApiError(method, path, status, text=text)
        if not (200 <= status < 300) or env.get("success") is False:
            raise ApiError(method, path, status, env.get("errors"), env.get("messages"), text)
        return env.get("result"), env

    def _acct(self) -> str:
        if not self.account_id:
            raise ValueError("no Cloudflare account selected")
        return f"/accounts/{_q(self.account_id)}"

    # ---------- who am I ----------
    def verify_token(self) -> bool:
        """True if Cloudflare accepts the token. Raises Unreachable, or ApiError on a Cloudflare outage."""
        if not looks_like_token(self.token):
            return False  # never put it in a header: urllib's error would repeat it
        try:
            result, _ = self.request("GET", "/user/tokens/verify")
            return isinstance(result, dict) and result.get("status", "active") == "active"
        except ApiError as e:
            if e.status >= 500:
                raise
        # Account-owned tokens can't use /user/tokens/verify: try listing accounts.
        try:
            self.request("GET", "/accounts", query={"per_page": 5})
            return True
        except ApiError as e:
            if e.status >= 500:
                raise
            return False

    def user_email(self) -> str | None:
        """Display only: tokens without "User Details: Read" can't see it."""
        try:
            result, _ = self.request("GET", "/user")
        except ApiError:
            return None
        return result.get("email") if isinstance(result, dict) else None

    def list_accounts(self) -> list:
        """[{"id", "name"}, ...]; empty if the token can't list accounts."""
        out = []
        page = 1
        while True:
            try:
                result, env = self.request("GET", "/accounts", query={"page": page, "per_page": 50})
            except ApiError:
                return out
            items = [a for a in (result or []) if isinstance(a, dict) and a.get("id")]
            out += [{"id": a["id"], "name": a.get("name", "")} for a in items]
            info = env.get("result_info") or {}
            if not items or page >= int(info.get("total_pages") or 1):
                return out
            page += 1

    # ---------- KV ----------
    def kv_list(self) -> list:
        """All KV namespaces: [{"id", "title"}, ...] (100 per page, by title)."""
        out = []
        page = 1
        while True:
            result, _ = self.request(
                "GET",
                f"{self._acct()}/storage/kv/namespaces",
                query={"per_page": 100, "order": "title", "direction": "asc", "page": page},
            )
            result = result or []
            out += result
            if len(result) < 100:
                return out
            page += 1

    def kv_create(self, title: str) -> str:
        result, _ = self.request("POST", f"{self._acct()}/storage/kv/namespaces", json_body={"title": title})
        return result["id"]

    def kv_delete(self, namespace_id: str) -> None:
        self.request("DELETE", f"{self._acct()}/storage/kv/namespaces/{_q(namespace_id)}")

    def _kv_value_path(self, namespace_id: str, key: str) -> str:
        return f"{self._acct()}/storage/kv/namespaces/{_q(namespace_id)}/values/{_q(key)}"

    def kv_get(self, namespace_id: str, key: str) -> str | None:
        """The raw value (this endpoint has no JSON envelope), or None if the key doesn't exist."""
        path = self._kv_value_path(namespace_id, key)
        status, data = self._send("GET", path)
        if status == 404:
            return None
        if not 200 <= status < 300:
            text = data.decode("utf-8", "replace")
            try:
                env = json.loads(text)
            except ValueError:
                env = {}
            env = env if isinstance(env, dict) else {}
            raise ApiError("GET", path, status, env.get("errors"), env.get("messages"), text)
        return data.decode("utf-8", "replace")

    def kv_put(self, namespace_id: str, key: str, value: str) -> None:
        self.request("PUT", self._kv_value_path(namespace_id, key), body=value.encode(), content_type="text/plain")

    # ---------- Worker ----------
    def upload_script(self, name: str, content_type: str, body: bytes):
        """Creates or replaces the Worker and deploys it (PUT /workers/scripts/{name})."""
        result, _ = self.request(
            "PUT",
            f"{self._acct()}/workers/scripts/{_q(name)}",
            query={"excludeScript": "true"},
            body=body,
            content_type=content_type,
        )
        return result

    def set_schedules(self, name: str, crons) -> None:
        self.request(
            "PUT", f"{self._acct()}/workers/scripts/{_q(name)}/schedules", json_body=[{"cron": c} for c in crons]
        )

    def set_workers_dev(self, name: str, enabled: bool = False, previews_enabled: bool = False) -> None:
        """No public workers.dev URL (preview URLs off too): the worker only runs on its schedule."""
        self.request(
            "POST",
            f"{self._acct()}/workers/scripts/{_q(name)}/subdomain",
            json_body={"enabled": enabled, "previews_enabled": previews_enabled},
            headers={"Cloudflare-Workers-Script-Api-Date": SUBDOMAIN_API_DATE},
        )

    def delete_script(self, name: str) -> None:
        """DELETE /workers/services/{name}?force=false."""
        self.request("DELETE", f"{self._acct()}/workers/services/{_q(name)}", query={"force": "false"})

    # ---------- live logs ----------
    def create_tail(self, name: str) -> dict:
        """{"id", "url" (wss://...), "expires_at"}. Body: a filter message with no filters."""
        result, _ = self.request("POST", f"{self._acct()}/workers/scripts/{_q(name)}/tails", json_body={"filters": []})
        return result

    def delete_tail(self, name: str, tail_id: str) -> None:
        self.request("DELETE", f"{self._acct()}/workers/scripts/{_q(name)}/tails/{_q(tail_id)}")


# ---------- the upload ----------
def clean_value(v) -> str:
    """A setting as plain text: no quotes, backslashes or line breaks."""
    if v is None:
        return ""
    if isinstance(v, bool):
        s = "true" if v else "false"
    elif isinstance(v, float) and v.is_integer():
        s = str(int(v))  # 3.0 -> "3"
    else:
        s = str(v)
    for ch in '"\\\n\r':
        s = s.replace(ch, "")
    return s


def upload_metadata(cfg: dict, secrets: dict | None) -> dict:
    """The `metadata` part of the Worker upload."""
    values = {
        "VISA_TYPES": cfg.get("visaTypes"),
        "WATCH": cfg.get("watch"),
        "REPEAT_GAP_MIN": cfg.get("repeatGap"),
        "NOTIFY": cfg.get("notify"),
        "LOW_BALANCE": cfg.get("lowBalance"),
    }
    bindings = [{"name": k, "type": "plain_text", "text": clean_value(values[k])} for k in VAR_NAMES]
    for k, v in (secrets or {}).items():
        if v is not None:
            # Secrets go as-is, never through a file.
            bindings.append({"name": k, "type": "secret_text", "text": str(v)})
    bindings.append({"name": "STATE", "type": "kv_namespace", "namespace_id": clean_value(cfg.get("kvId"))})
    return {
        "main_module": MAIN_MODULE,
        "bindings": bindings,
        "compatibility_date": COMPATIBILITY_DATE,
        "compatibility_flags": list(COMPATIBILITY_FLAGS),
        "keep_bindings": list(KEEP_BINDINGS),
    }


def _disposition(name: str, filename: str | None = None) -> str:
    esc = lambda s: s.replace('"', "%22").replace("\r", "%0D").replace("\n", "%0A")  # noqa: E731 - as undici's FormData
    d = f'Content-Disposition: form-data; name="{esc(name)}"'
    return d + (f'; filename="{esc(filename)}"' if filename is not None else "")


def build_upload(cfg: dict, secrets: dict | None, root, boundary: str | None = None):
    """Builds the multipart/form-data body for PUT /workers/scripts/{name}.

    Returns (content_type, body_bytes). Reads MODULES from `root`; raises FileNotFoundError if one is missing.
    """
    metadata = json.dumps(upload_metadata(cfg, secrets), separators=(",", ":")).encode()
    files = []
    for name in MODULES:
        with open(os.path.join(str(root), *name.split("/")), "rb") as f:
            files.append((name, f.read()))
    while True:
        b = boundary or f"----slotwatch{uuid.uuid4().hex}"
        if not any(b.encode() in part for part in [metadata] + [c for _, c in files]):
            break
        if boundary:
            raise ValueError("boundary appears in the upload")
    lines = [f"--{b}\r\n{_disposition('metadata')}\r\n\r\n".encode() + metadata + b"\r\n"]
    for name, content in files:
        head = f"--{b}\r\n{_disposition(name, name)}\r\nContent-Type: {PYTHON_MODULE_TYPE}\r\n\r\n"
        lines.append(head.encode() + content + b"\r\n")
    lines.append(f"--{b}--\r\n".encode())
    return f"multipart/form-data; boundary={b}", b"".join(lines)


# ---------- minimal websocket client (RFC 6455), for the tail ----------
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
OP_CONT, OP_TEXT, OP_BINARY, OP_CLOSE, OP_PING, OP_PONG = 0x0, 0x1, 0x2, 0x8, 0x9, 0xA
MAX_FRAME = 64 * 1024 * 1024


class WebSocketError(Exception):
    pass


def _mask(data: bytes, key: bytes) -> bytes:
    n = len(data)
    if not n:
        return b""
    k = (key * (n // 4 + 1))[:n]
    return (int.from_bytes(data, "big") ^ int.from_bytes(k, "big")).to_bytes(n, "big")


def encode_frame(opcode: int, payload: bytes = b"", *, fin: bool = True, mask_key: bytes | None = None) -> bytes:
    """One frame. Clients must mask (mask_key = 4 random bytes); servers must not."""
    head = bytearray([(0x80 if fin else 0) | opcode])
    mbit = 0x80 if mask_key is not None else 0
    n = len(payload)
    if n < 126:
        head.append(mbit | n)
    elif n < 65536:
        head.append(mbit | 126)
        head += struct.pack("!H", n)
    else:
        head.append(mbit | 127)
        head += struct.pack("!Q", n)
    if mask_key is not None:
        head += mask_key
        payload = _mask(payload, mask_key)
    return bytes(head) + payload


def parse_frame(buf):
    """(fin, opcode, payload, bytes_used) for the first complete frame in `buf`, or None if incomplete."""
    if len(buf) < 2:
        return None
    b0, b1 = buf[0], buf[1]
    if b0 & 0x70:
        raise WebSocketError("server used a websocket extension we didn't ask for")
    fin, opcode = bool(b0 & 0x80), b0 & 0x0F
    masked, n, pos = bool(b1 & 0x80), b1 & 0x7F, 2
    if n == 126:
        if len(buf) < 4:
            return None
        n, pos = struct.unpack_from("!H", buf, 2)[0], 4
    elif n == 127:
        if len(buf) < 10:
            return None
        n, pos = struct.unpack_from("!Q", buf, 2)[0], 10
    if n > MAX_FRAME:
        raise WebSocketError(f"frame too large ({n} bytes)")
    key = b""
    if masked:
        if len(buf) < pos + 4:
            return None
        key, pos = bytes(buf[pos : pos + 4]), pos + 4
    if len(buf) < pos + n:
        return None
    payload = bytes(buf[pos : pos + n])
    return fin, opcode, (_mask(payload, key) if masked else payload), pos + n


class WebSocket:
    """Client side only: handshake, read (fragmented, extended lengths), auto-pong, masked writes."""

    def __init__(self, sock, leftover: bytes = b""):
        self.sock = sock
        self._buf = bytearray(leftover)
        self._frag_op = None
        self._frags = []
        self.close_sent = False
        self.closed = False

    @classmethod
    def connect(cls, url: str, protocol: str | None = None, headers=None, timeout: float = 30, ssl_context=None):
        u = urllib.parse.urlsplit(url)
        if u.scheme not in ("ws", "wss") or not u.hostname:
            raise WebSocketError(f"not a websocket URL: {url}")
        secure = u.scheme == "wss"
        port = u.port or (443 if secure else 80)
        sock = socket.create_connection((u.hostname, port), timeout=timeout)
        try:
            if secure:
                sock = (ssl_context or ssl.create_default_context()).wrap_socket(sock, server_hostname=u.hostname)
            key = base64.b64encode(os.urandom(16)).decode()
            host = f"[{u.hostname}]" if ":" in u.hostname else u.hostname
            if u.port and u.port != (443 if secure else 80):
                host += f":{u.port}"
            lines = [
                f"GET {(u.path or '/') + (f'?{u.query}' if u.query else '')} HTTP/1.1",
                f"Host: {host}",
                "Upgrade: websocket",
                "Connection: Upgrade",
                f"Sec-WebSocket-Key: {key}",
                "Sec-WebSocket-Version: 13",
            ]
            if protocol:
                lines.append(f"Sec-WebSocket-Protocol: {protocol}")
            lines += [f"{k}: {v}" for k, v in (headers or {}).items()]
            sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode())
            data = b""
            while b"\r\n\r\n" not in data:
                chunk = sock.recv(4096)
                if not chunk:
                    raise WebSocketError("connection closed during the websocket handshake")
                data += chunk
                if len(data) > 65536:
                    raise WebSocketError("websocket handshake response too large")
            head, _, rest = data.partition(b"\r\n\r\n")
            status_line, *header_lines = head.decode("latin-1").split("\r\n")
            parts = status_line.split(" ", 2)
            if len(parts) < 2 or parts[1] != "101":
                raise WebSocketError(f"websocket handshake refused: {status_line}")
            got = {}
            for line in header_lines:
                k, _, v = line.partition(":")
                got[k.strip().lower()] = v.strip()
            expect = base64.b64encode(hashlib.sha1((key + WS_GUID).encode()).digest()).decode()
            if got.get("upgrade", "").lower() != "websocket" or got.get("sec-websocket-accept") != expect:
                raise WebSocketError("websocket handshake answer doesn't match")
            if protocol and got.get("sec-websocket-protocol") not in (None, protocol):
                raise WebSocketError(f"server picked websocket protocol {got['sec-websocket-protocol']!r}")
            return cls(sock, rest)
        except BaseException:
            sock.close()
            raise

    def settimeout(self, t) -> None:
        self.sock.settimeout(t)

    def _write(self, opcode: int, payload: bytes = b"") -> None:
        self.sock.sendall(encode_frame(opcode, payload, mask_key=os.urandom(4)))

    def send_text(self, text: str) -> None:
        self._write(OP_TEXT, text.encode())

    def ping(self, payload: bytes = b"") -> None:
        self._write(OP_PING, payload)

    def recv(self):
        """Next message: ("text", str) | ("binary", bytes) | ("pong", bytes) | ("close", code).

        Pings are answered here. Raises socket.timeout if the socket timeout passes with no
        complete message (nothing read so far is lost), ConnectionError if the peer just hangs up.
        """
        while True:
            frame = parse_frame(self._buf)
            if frame is None:
                chunk = self.sock.recv(65536)
                if not chunk:
                    self.closed = True
                    raise ConnectionError("the connection closed without a websocket close frame")
                self._buf += chunk
                continue
            fin, opcode, payload, used = frame
            del self._buf[:used]
            if opcode == OP_PING:
                self._write(OP_PONG, payload)
            elif opcode == OP_PONG:
                return "pong", payload
            elif opcode == OP_CLOSE:
                code = struct.unpack("!H", payload[:2])[0] if len(payload) >= 2 else 1005
                if not self.close_sent:
                    try:
                        self._write(OP_CLOSE, payload[:2])
                    except OSError:
                        pass
                    self.close_sent = True
                self.closed = True
                return "close", code
            elif opcode in (OP_TEXT, OP_BINARY):
                if self._frag_op is not None:
                    raise WebSocketError("new message started inside a fragmented one")
                if fin:
                    return self._deliver(opcode, payload)
                self._frag_op, self._frags = opcode, [payload]
            elif opcode == OP_CONT:
                if self._frag_op is None:
                    raise WebSocketError("continuation frame without a message")
                self._frags.append(payload)
                if fin:
                    op, data = self._frag_op, b"".join(self._frags)
                    self._frag_op, self._frags = None, []
                    return self._deliver(op, data)
            else:
                raise WebSocketError(f"unknown websocket opcode {opcode}")

    @staticmethod
    def _deliver(opcode: int, data: bytes):
        return ("text", data.decode("utf-8", "replace")) if opcode == OP_TEXT else ("binary", data)

    def close(self, code: int = 1000) -> None:
        try:
            if not self.close_sent and not self.closed:
                self.close_sent = True
                self._write(OP_CLOSE, struct.pack("!H", code))
        except OSError:
            pass
        finally:
            try:
                self.sock.close()
            except OSError:
                pass


class TailLost(Exception):
    """The live-log connection dropped; the CLI reconnects."""


class Tail:
    """One live-log session: create the tail, connect, stream events, delete the tail."""

    PING_EVERY = 10  # seconds. No pong by the next ping = connection lost.

    def __init__(self, client: Client, script: str):
        self.client = client
        self.script = script
        self.id = None
        self.expires_at = None
        self.ws = None

    def open(self) -> None:
        rec = self.client.create_tail(self.script)
        self.id, self.expires_at = rec["id"], rec.get("expires_at")
        self.ws = WebSocket.connect(rec["url"], TAIL_PROTOCOL, {"User-Agent": USER_AGENT})
        self.ws.send_text(json.dumps({"debug": False}))  # what wrangler sends right after connecting
        self.ws.settimeout(1.0)  # wake up regularly for keep-alive pings (and Ctrl-C on Windows)

    def events(self):
        """Yields each trace-v1 event as a dict. Returns when Cloudflare ends the tail normally."""
        last_ping, waiting = time.monotonic(), False
        while True:
            try:
                kind, data = self.ws.recv()
            except socket.timeout:
                kind, data = None, None
            except (OSError, WebSocketError) as e:
                raise TailLost(str(e) or type(e).__name__) from None
            if kind in ("text", "binary"):
                try:
                    ev = json.loads(data if isinstance(data, str) else data.decode("utf-8", "replace"))
                except ValueError:
                    ev = None
                if isinstance(ev, dict):
                    yield ev
            elif kind == "pong":
                waiting = False
            elif kind == "close":
                if data == 1000:
                    return
                raise TailLost(f"closed with code {data}")
            if time.monotonic() - last_ping >= self.PING_EVERY:
                if waiting:
                    raise TailLost("no answer to a keep-alive ping")
                try:
                    self.ws.ping(b"slotwatch tail ping")
                except OSError as e:
                    raise TailLost(str(e)) from None
                last_ping, waiting = time.monotonic(), True

    def close(self) -> None:
        """Best effort: close the socket and delete the tail on Cloudflare."""
        if self.ws:
            self.ws.close()
            self.ws = None
        if self.id:
            tail_id, self.id = self.id, None
            try:
                self.client.delete_tail(self.script, tail_id)
            except (ApiError, Unreachable):
                pass
