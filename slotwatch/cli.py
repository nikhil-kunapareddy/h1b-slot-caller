"""Visa slot caller CLI (standard library only).

  python3 -m slotwatch setup         ask for Cloudflare + Twilio details, check them, deploy, test call
  python3 -m slotwatch status        is it running, last alert, last error, latest sightings
  python3 -m slotwatch test-call     ring your phone once through the deployed worker
  python3 -m slotwatch test-message  send one error-channel test message through the deployed worker
  python3 -m slotwatch logs          watch the worker live
  python3 -m slotwatch remove        delete the worker and its storage

Every prompt can be answered by an environment variable instead (see README), so
setup also runs without a terminal: `... python3 -m slotwatch setup --yes`.
"""

from __future__ import annotations

import base64
import json
import os
import re
import signal
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime
from http.client import HTTPException
from pathlib import Path

from . import cloudflare as cf
from .core import BASE_URL, CLI, USER_AGENT, now_ms, page_url, parse_iso, parse_slots, round_half_up

ROOT = Path(__file__).resolve().parent.parent  # the repo: worker.py, slotwatch/, slotwatch.config.json
CONFIG_FILE = ROOT / "slotwatch.config.json"
TYPES_URL = BASE_URL
UA = {"User-Agent": USER_AGENT}
TOKEN_URL = "https://dash.cloudflare.com/profile/api-tokens"
APP_DIR = "h1b-slot-caller"

YES = False  # --yes / -y: accept defaults
TTY = False  # set in main(): stdin and stdout are both a terminal


# ---------- output ----------
def _paint(code):
    def paint(s) -> str:
        out = getattr(sys.stdout, "isatty", None)
        return f"\x1b[{code}m{s}\x1b[0m" if out and out() else str(s)

    return paint


green, red, yellow, dim, bold = _paint("32"), _paint("31"), _paint("33"), _paint("2"), _paint("1")


def _out(s: str = "") -> None:
    print(s, flush=True)


def ok(m) -> None:
    _out(f"  {green('✓')} {m}")


def warn(m) -> None:
    _out(f"  {yellow('!')} {m}")


def info(m) -> None:
    _out(f"  {m}")


def step(n, title) -> None:
    _out(f"\n{bold(f'Step {n} of 6 · {title}')}")


class Abort(Exception):
    """A friendly error: printed as `✗ message` on stderr, exit 1."""


def die(m):
    raise Abort(m)


def ago(iso: str) -> str:
    m = round_half_up((now_ms() - parse_iso(iso)) / 60e3)
    if m < 1:
        return "just now"
    if m < 120:
        return f"{m} min ago"
    if m < 2880:
        return f"{round_half_up(m / 60)} h ago"
    return f"{round_half_up(m / 1440)} days ago"


def _num_str(v) -> str:
    """3.0 -> "3", 2.5 -> "2.5"."""
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(v)


# ---------- prompts ----------
def read_line(prompt: str) -> str:
    try:
        return input(prompt)
    except EOFError:
        raise KeyboardInterrupt from None  # Ctrl-D: same as Ctrl-C


def _clean_hidden(value: str) -> str:
    value = re.sub(r"\x1b\[[0-9;]*~", "", value)  # drop bracketed-paste markers
    return re.sub(r"[\x00-\x1f\x7f]", "", value)


def _show_length(value: str, same_line: bool = True) -> None:
    if value:
        sys.stdout.write(f"{' ' if same_line else '  '}{dim(f'({len(value)} characters)')}\n")
    else:
        sys.stdout.write("\n" if same_line else "")
    sys.stdout.flush()


def read_hidden(prompt: str) -> str:
    """Reads without echoing, then shows only the length so you can tell a paste worked."""
    try:
        import termios
    except ImportError:
        termios = None
    if termios is not None:
        try:
            fd = sys.stdin.fileno()
            old = termios.tcgetattr(fd)
        except (termios.error, ValueError, OSError):
            old = None
        if old is not None:
            return _read_hidden_posix(prompt, fd, old, termios)
    try:
        import msvcrt
    except ImportError:
        msvcrt = None
    if msvcrt is not None:
        return _read_hidden_windows(prompt, msvcrt)
    import getpass

    value = _clean_hidden(getpass.getpass(prompt))
    _show_length(value, same_line=False)
    return value


def _read_hidden_posix(prompt: str, fd: int, old, termios) -> str:
    import codecs

    sys.stdout.write(prompt)
    sys.stdout.flush()
    new = termios.tcgetattr(fd)
    # Raw mode: no echo, no line-length limit, and Ctrl-C arrives as \x03 (handled below).
    new[3] &= ~(termios.ECHO | termios.ICANON | termios.ISIG)
    new[6][termios.VMIN], new[6][termios.VTIME] = 1, 0
    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    value = ""
    try:
        termios.tcsetattr(fd, termios.TCSAFLUSH, new)
        while True:
            chunk = os.read(fd, 1024)
            done = not chunk
            for ch in decoder.decode(chunk, final=done):
                if ch in "\r\n":
                    done = True
                    break
                if ch == "\x03":
                    raise KeyboardInterrupt
                if ch in "\x7f\b":
                    value = value[:-1]
                else:
                    value += ch
            if done:
                break
    except KeyboardInterrupt:
        sys.stdout.write("\n")
        raise
    finally:
        termios.tcsetattr(fd, termios.TCSAFLUSH, old)
    value = _clean_hidden(value)
    _show_length(value)
    return value


def _read_hidden_windows(prompt: str, msvcrt) -> str:
    sys.stdout.write(prompt)
    sys.stdout.flush()
    value = ""
    while True:
        ch = msvcrt.getwch()
        if ch in "\r\n":
            break
        if ch == "\x03":
            sys.stdout.write("\n")
            raise KeyboardInterrupt
        if ch in "\x00\xe0":  # arrow/function keys come as two characters
            msvcrt.getwch()
            continue
        if ch == "\b":
            value = value[:-1]
        else:
            value += ch
    value = _clean_hidden(value)
    _show_length(value)
    return value


def _no_error(_v) -> str:
    return ""


def ask(label: str, *, default: str = "", hidden: bool = False, env_var: str | None = None, validate=_no_error) -> str:
    from_env = (os.environ.get(env_var) or "").strip() if env_var else ""
    if from_env:
        err = validate(from_env)
        if err:
            die(f"${env_var}: {err}")
        info(f"{label}: {dim('(hidden)') if hidden else from_env} {dim(f'from ${env_var}')}")
        return from_env
    if not TTY:
        if default != "" and not validate(default):
            return default
        die(f'"{label}" is needed. Run this in a terminal{f", or set ${env_var}" if env_var else ""}.')
    while True:
        prompt = f"  {label}{dim(f' [{default}]') if default != '' else ''}: "
        v = (read_hidden(prompt) if hidden else read_line(prompt)).strip() or default
        err = validate(v)
        if not err:
            return v
        warn(err)


def confirm(label: str, default: bool = True) -> bool:
    if YES:
        return True
    if not TTY:
        die(f'"{label}" needs an answer. Add --yes to accept the defaults without a terminal.')
    while True:
        a = read_line(f"  {label} {dim('[Y/n]' if default else '[y/N]')}: ").strip().lower()
        if not a:
            return default
        if a in ("y", "yes"):
            return True
        if a in ("n", "no"):
            return False


def choose(label: str, options: list, default: int = 0) -> int:
    if not TTY:
        if YES:
            return default
        die(f'"{label}" needs an answer. Add --yes to pick option {default + 1}.')
    info(label)
    for i, o in enumerate(options):
        info(f"  {bold(str(i + 1))}) {o}")
    while True:
        a = read_line(f"  Choose 1-{len(options)} {dim(f'[{default + 1}]')}: ").strip()
        try:
            n = int(a) - 1 if a else default
        except ValueError:
            continue
        if 0 <= n < len(options):
            return n


# ---------- HTTP (Twilio, Telegram, ntfy, checkvisaslots) ----------
def http(method: str, url: str, *, headers=None, data: bytes | None = None, service: str, timeout: float = 30):
    """(status, text). Any HTTP status comes back; only a network failure stops with a friendly error."""
    req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        try:
            body = e.read().decode("utf-8", "replace")
        except OSError:
            body = ""
        return e.code, body
    except (urllib.error.URLError, OSError, ValueError, HTTPException) as e:
        die(f"Couldn't reach {service}: {cf.describe_network_error(e)}")


def _json(text: str) -> dict:
    try:
        v = json.loads(text)
    except ValueError:
        return {}
    return v if isinstance(v, dict) else {}


def load_config() -> dict:
    try:
        c = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return c if isinstance(c, dict) else {}


def save_config(c: dict) -> None:
    CONFIG_FILE.write_text(json.dumps(c, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


# ---------- Cloudflare token on this computer ----------
def token_file() -> Path:
    """$XDG_CONFIG_HOME/h1b-slot-caller/cloudflare-token (default ~/.config/...; %APPDATA% on Windows)."""
    base = os.environ.get("XDG_CONFIG_HOME", "")
    if not base or not os.path.isabs(base):
        if os.name == "nt":
            base = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        else:
            base = str(Path.home() / ".config")
    return Path(base) / APP_DIR / "cloudflare-token"


def load_saved_token() -> str:
    try:
        return token_file().read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return ""


def save_token(token: str) -> Path:
    path = token_file()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(token + "\n")
    try:
        os.chmod(str(path), 0o600)  # in case the file was already there with looser permissions
    except OSError:
        pass
    return path


def delete_saved_token() -> bool:
    try:
        token_file().unlink()
        return True
    except OSError:
        return False


# ---------- Cloudflare ----------
def whoami(token: str):
    """None if Cloudflare rejects the token, else {"email", "accounts"}."""
    client = cf.Client(token)
    try:
        if not client.verify_token():
            return None
        return {"email": client.user_email(), "accounts": client.list_accounts()}
    except cf.ApiError as e:
        die(f"Cloudflare's API had a problem ({e.detail}). Try again in a minute.")
    except cf.Unreachable as e:
        die(f"Couldn't reach Cloudflare: {e}")


def _as_email(who, fmt: str) -> str:
    return fmt.format(who["email"]) if who and who.get("email") else ""


def connect_cloudflare(cfg: dict, *, quiet: bool = False) -> cf.Client:
    """Finds a working API token ($CLOUDFLARE_API_TOKEN, the saved one, or a pasted one) and the account."""
    env_token = (os.environ.get("CLOUDFLARE_API_TOKEN") or "").strip()
    token, who = "", None
    if env_token:
        who = whoami(env_token)
        if not who:
            die("Cloudflare rejected the token in $CLOUDFLARE_API_TOKEN.")
        token = env_token
        if not quiet:
            ok("Using the Cloudflare API token from $CLOUDFLARE_API_TOKEN")
    else:
        saved = load_saved_token()
        saved_who = whoami(saved) if saved else None
        if saved and not saved_who:
            if not TTY:
                die(
                    f"Cloudflare rejected the token saved in {token_file()}. Set $CLOUDFLARE_API_TOKEN, "
                    "or run this in a terminal to paste a new one."
                )
            warn("Cloudflare rejected the token saved on this computer (it may have expired or been deleted).")
        if saved_who and (
            quiet or confirm(f"Use the Cloudflare token saved on this computer{_as_email(saved_who, ' ({})')}?")
        ):
            token, who = saved, saved_who
            if not quiet:
                ok(f"Using the saved Cloudflare token{_as_email(who, ' for {}')}")
        else:
            if not TTY:
                die("Not connected to Cloudflare. Set $CLOUDFLARE_API_TOKEN, or run this in a terminal.")
            info("Cloudflare connects with an API token. To make one:")
            info(f"  1. Open {bold(TOKEN_URL)} and click Create Token")
            info('  2. Next to "Edit Cloudflare Workers", click Use template, then Continue to summary, Create Token')
            info("  3. Copy the token and paste it here")
            tries = 0
            while True:
                tries += 1
                token = ask(
                    "Cloudflare API token (hidden)", hidden=True, validate=lambda v: "" if v else "Paste the token"
                )
                who = whoami(token)
                if who:
                    break
                if tries >= 3:
                    die("Cloudflare rejected the token 3 times.")
                warn("Cloudflare rejected that token. Check that you copied all of it.")
            ok(f"Connected to Cloudflare{_as_email(who, ' as {}')}")
            if confirm("Save the token on this computer?", True):
                path = save_token(token)
                ok(f"Saved the token in {path} {dim('(only you can read it)')}")
            elif saved and not saved_who:
                delete_saved_token()  # the rejected one is no use

    accounts = [a for a in (who.get("accounts") or []) if isinstance(a, dict) and a.get("id")]
    acct = (os.environ.get("CLOUDFLARE_ACCOUNT_ID") or "").strip() or cfg.get("accountId") or ""
    if acct and accounts and not any(a["id"] == acct for a in accounts):
        acct = ""  # saved account not on this login
    if acct and not re.fullmatch(r"[0-9a-f]{32}", acct):
        acct = ""
    if not acct:
        if len(accounts) == 1:
            acct = accounts[0]["id"]
        elif len(accounts) > 1:
            i = choose(
                "Which Cloudflare account should run the watcher?", [f"{a['name']} {dim(a['id'])}" for a in accounts]
            )
            acct = accounts[i]["id"]
        else:
            acct = ask(
                "Cloudflare Account ID (dashboard → Workers & Pages, right-hand sidebar)",
                env_var="CLOUDFLARE_ACCOUNT_ID",
                validate=lambda v: "" if re.fullmatch(r"[0-9a-f]{32}", v) else "It's 32 letters and numbers",
            )
    if not quiet:
        name = next((a["name"] for a in accounts if a["id"] == acct), "")
        ok(f"Cloudflare account: {name} {dim(acct)}")
    return cf.Client(token, acct)


# ---------- Twilio ----------
def normalize_phone(v: str) -> str:
    p = re.sub(r"[\s().-]", "", v)
    if p.startswith("00"):
        p = "+" + p[2:]
    return p


def phone_error(p: str) -> str:
    if re.fullmatch(r"\+[1-9][0-9]{7,14}", p):
        return ""
    return "Use the international format with country code, like +16505550123 or +919876543210"


def _twilio_auth(sid: str, token: str) -> dict:
    return {"Authorization": "Basic " + base64.b64encode(f"{sid}:{token}".encode()).decode()}


def twilio_get(sid: str, token: str, path: str) -> dict:
    status, text = http(
        "GET",
        f"https://api.twilio.com/2010-04-01/Accounts/{sid}{path}",
        headers=_twilio_auth(sid, token),
        service="Twilio",
    )
    return {"status": status, "body": _json(text)}


def twilio_post(sid: str, token: str, path: str, params: dict) -> dict:
    status, text = http(
        "POST",
        f"https://api.twilio.com/2010-04-01/Accounts/{sid}{path}",
        headers={**_twilio_auth(sid, token), "Content-Type": "application/x-www-form-urlencoded"},
        data=urllib.parse.urlencode(params).encode(),
        service="Twilio",
    )
    return {"status": status, "body": _json(text)}


def connect_twilio(cfg: dict) -> dict:
    from_env = bool(os.environ.get("TWILIO_SID") or os.environ.get("TWILIO_TOKEN"))
    tries = 0
    while True:
        tries += 1
        sid = ask(
            "Twilio Account SID (starts with AC; Twilio console home page)",
            default=cfg.get("twilioSid") or "",
            env_var="TWILIO_SID",
            validate=lambda v: (
                "" if re.fullmatch(r"AC[0-9a-fA-F]{32}", v) else "It's AC followed by 32 letters and numbers"
            ),
        )
        token = ask(
            "Twilio Auth Token (hidden)",
            hidden=True,
            env_var="TWILIO_TOKEN",
            validate=lambda v: "" if v else "Paste the Auth Token (Twilio console home page → API keys & auth tokens)",
        )
        r = twilio_get(sid, token, ".json")
        if r["status"] == 200:
            account = r["body"]
            break
        why = f"Twilio rejected that SID and token (HTTP {r['status']})."
        if from_env or not TTY or tries >= 3:
            die(why)
        warn(f"{why} Try again.")
    if account.get("status") != "active":
        die(f'Your Twilio account is "{account.get("status")}", not active.')
    trial = account.get("type") == "Trial"
    ok(f'Twilio account "{account.get("friendly_name")}" ({"free trial" if trial else "paid"})')

    nums = twilio_get(sid, token, "/IncomingPhoneNumbers.json?PageSize=100")
    voice_nums = [
        n
        for n in (nums["body"].get("incoming_phone_numbers") or [])
        if isinstance(n, dict) and (n.get("capabilities") or {}).get("voice") is not False
    ]
    voice = [n.get("phone_number") for n in voice_nums]
    if not voice:
        die(
            "Your Twilio account has no phone number yet. In the Twilio console open Communications → "
            "Phone numbers & senders → Set up a new phone number (trial accounts must upgrade first), then run setup again."
        )
    frm = normalize_phone(os.environ["TWILIO_FROM"]) if os.environ.get("TWILIO_FROM") else ""
    if frm and frm not in voice:
        die(f"$TWILIO_FROM {frm} isn't a number on this Twilio account.")
    if not frm:
        if len(voice) == 1:
            frm = voice[0]
        else:
            saved = cfg.get("fromNumber")
            frm = voice[
                choose("Which Twilio number should call you?", voice, voice.index(saved) if saved in voice else 0)
            ]
    ok(f"Calls will come from {frm}")

    to = normalize_phone(
        ask(
            "Your phone number to ring",
            default=cfg.get("toNumber") or "",
            env_var="TO_NUMBER",
            validate=lambda v: phone_error(normalize_phone(v)),
        )
    )
    if to == frm:
        die("That's your Twilio number. Enter your own phone number.")
    if trial:
        v = twilio_get(sid, token, f"/OutgoingCallerIds.json?PhoneNumber={urllib.parse.quote(to, safe='')}")
        if not (v["body"].get("outgoing_caller_ids") or []):
            die(
                f"Trial accounts can only call verified numbers, and {to} isn't verified yet. Add it in the Twilio "
                "console under Communications → Voice → Overview → Try out Voice, then run setup again."
            )
        ok(f"{to} is verified on your trial account")
    if not to.startswith("+1"):
        warn(
            "Calling outside the US/Canada: in the Twilio console, open Voice → Settings → Geo permissions and allow your country."
        )
    from_num = next((n for n in voice_nums if n.get("phone_number") == frm), {})
    from_sms = (from_num.get("capabilities") or {}).get("sms") is not False
    return {"sid": sid, "token": token, "from": frm, "to": to, "trial": trial, "fromSms": from_sms}


# ---------- error messages ----------
SMS_HINTS = {
    30034: "US carriers block texts from unregistered numbers. Register under Messaging → Regulatory Compliance in the Twilio console, or pick Telegram or ntfy.",
    30032: "Toll-free numbers must be verified before they can text. Pick Telegram or ntfy, or verify it in the Twilio console.",
    30007: "The carrier filtered the text as spam. Pick Telegram or ntfy.",
    21608: "Trial accounts can only text verified numbers.",
    21408: "Texts to that country aren't allowed yet. Enable it under Messaging → Settings → Geo permissions.",
    21612: "Twilio can't text that number from this one. Pick Telegram or ntfy.",
}


def sms_hint(code) -> str:
    try:
        code = int(code)
    except (TypeError, ValueError):
        return ""
    return f" {SMS_HINTS[code]}" if code in SMS_HINTS else ""


def describe_notify(cfg: dict):
    bot = cfg.get("telegramBot")
    return {
        "sms": f"texts to {cfg.get('toNumber')}",
        "telegram": f"Telegram{f' (@{bot})' if bot else ''}",
        "ntfy": "the ntfy app",
        "none": "nowhere (one call a day if the watcher breaks)",
    }.get(cfg.get("notify") or "none")


def test_sms(tw: dict) -> bool:
    info("Sending a test text...")
    r = twilio_post(
        tw["sid"],
        tw["token"],
        "/Messages.json",
        {"To": tw["to"], "From": tw["from"], "Body": "Visa slot watcher: test text. Error messages will arrive here."},
    )
    if r["status"] >= 300:
        why = r["body"].get("message") or f"HTTP {r['status']}"
        warn(f"Twilio refused the text: {why}.{sms_hint(r['body'].get('code'))}")
        return False
    for _ in range(5):
        time.sleep(3)
        s = twilio_get(tw["sid"], tw["token"], f"/Messages/{r['body'].get('sid')}.json")["body"]
        if s.get("status") in ("failed", "undelivered"):
            warn(f"The text wasn't delivered (Twilio error {s.get('error_code')}).{sms_hint(s.get('error_code'))}")
            return False
        if s.get("status") == "delivered":
            break
    return confirm("Did the test text arrive on your phone?")


def tg(token: str, method: str, body: dict | None = None, timeout: float = 30) -> dict:
    status, text = http(
        "POST" if body else "GET",
        f"https://api.telegram.org/bot{token}/{method}",
        headers={"Content-Type": "application/json"} if body else {},
        data=json.dumps(body).encode() if body else None,
        service="Telegram",
        timeout=timeout,
    )
    return _json(text)


def setup_telegram(cfg: dict):
    if not os.environ.get("TELEGRAM_TOKEN"):
        info("In Telegram, open a chat with @BotFather, send /newbot, and pick any name.")
        info("It replies with a token like 123456789:AAE...")
    token = ask(
        "Telegram bot token (hidden)",
        hidden=True,
        env_var="TELEGRAM_TOKEN",
        validate=lambda v: (
            "" if re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]{20,}", v) else "It looks like 123456789:AAE..., copy all of it"
        ),
    )
    me = tg(token, "getMe")
    if not me.get("ok"):
        if os.environ.get("TELEGRAM_TOKEN"):
            die("Telegram rejected $TELEGRAM_TOKEN.")
        warn("Telegram rejected that token.")
        return None
    username = (me.get("result") or {}).get("username")
    cfg["telegramBot"] = username
    chat_id = (os.environ.get("TELEGRAM_CHAT_ID") or "").strip()
    if not chat_id:
        if not TTY:
            die("Set $TELEGRAM_CHAT_ID too, or run this in a terminal.")
        info(f"Open {bold(f'https://t.me/{username}')} and tap {bold('Start')}. Waiting up to 3 minutes...")
        start = time.monotonic()
        while not chat_id and time.monotonic() - start < 180:
            u = tg(token, "getUpdates?timeout=20", timeout=40)
            for x in reversed(u.get("result") or []):
                cid = ((x.get("message") or {}).get("chat") or {}).get("id") if isinstance(x, dict) else None
                if cid:
                    chat_id = str(cid)
                    break
        if not chat_id:
            warn("No message reached the bot within 3 minutes.")
            return None
        ok("Found your Telegram chat")
    if TTY:
        r = tg(
            token,
            "sendMessage",
            {"chat_id": chat_id, "text": "Visa slot watcher: test message. Error messages will arrive here."},
        )
        if not r.get("ok"):
            warn(f"Telegram couldn't send to that chat: {r.get('description')}")
            return None
        if not confirm("Did the test message arrive in Telegram?"):
            return None
    return {"notify": "telegram", "secrets": {"TELEGRAM_TOKEN": token, "TELEGRAM_CHAT_ID": chat_id}}


def setup_ntfy():
    random_topic = "visa-slots-" + base64.urlsafe_b64encode(os.urandom(12)).decode().rstrip("=")
    topic = (os.environ.get("NTFY_TOPIC") or random_topic).strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", topic):
        die("$NTFY_TOPIC can only use letters, numbers, - and _ (up to 64).")
    if TTY:
        if not os.environ.get("NTFY_TOPIC"):
            info("1. Install the ntfy app (App Store or Google Play).")
            info("2. Tap +, then subscribe to this topic:")
            info(f"   {bold(topic)}")
            info(dim("   Treat the topic like a password: anyone who knows it can read these messages."))
            read_line("  Press Enter once you've subscribed: ")
        status, _ = http(
            "POST",
            f"https://ntfy.sh/{topic}",
            headers={"Title": "Visa slot watcher", "Tags": "warning"},
            data=b"Test message. Error messages will arrive here.",
            service="ntfy.sh",
        )
        if not 200 <= status < 300:
            warn(f"ntfy refused the message (HTTP {status}).")
            return None
        if not confirm("Did the test message arrive in the ntfy app?"):
            return None
    return {"notify": "ntfy", "secrets": {"NTFY_TOPIC": topic}}


def choose_messages(cfg: dict, tw) -> dict:
    """Returns {"notify", "secrets"}. `tw` is None when the saved Twilio details are kept."""
    info(dim("You get a message when the watcher can't read the site, a call fails or isn't picked up,"))
    info(dim("or Twilio credit runs low. Slot alerts are always calls."))
    ids = ["sms", "telegram", "ntfy", "none"]
    to_number = (tw or {}).get("to") or cfg.get("toNumber")
    labels = [
        f"Text message to {to_number} through Twilio {dim('(no extra setup; some US numbers need Twilio registration to text)')}",
        f"Telegram {dim('(free; you make a bot with @BotFather in 2 minutes)')}",
        f"ntfy phone app {dim('(free, no account)')}",
        f"No messages {dim('(one call a day if the watcher breaks)')}",
    ]
    while True:
        env_notify = os.environ.get("NOTIFY")
        if env_notify:
            ch = env_notify.strip().lower()
            if ch not in ids:
                die(f"$NOTIFY must be one of: {', '.join(ids)}")
            info(f"Error messages: {ch} {dim('from $NOTIFY')}")
        else:
            saved = cfg.get("notify") or "sms"
            ch = ids[choose("Where should error messages go?", labels, ids.index(saved) if saved in ids else 0)]
        result = None
        if ch == "sms":
            if tw and not tw.get("fromSms"):
                warn(f"{tw['from']} can't send texts.")
            elif not tw or not TTY or test_sms(tw):
                result = {"notify": "sms", "secrets": {}}
        elif ch == "telegram":
            result = setup_telegram(cfg)
        elif ch == "ntfy":
            result = setup_ntfy()
        else:
            result = {"notify": "none", "secrets": {}}
        if result:
            ok(f"Error messages go to {describe_notify({**cfg, **result, 'toNumber': to_number})}")
            return result
        if os.environ.get("NOTIFY") or not TTY:
            die("Error messages don't work with that choice yet.")
        info("Pick another option.")


# ---------- what to watch ----------
def choose_watch(cfg: dict) -> dict:
    info(dim(f"Visa types are the page names at {TYPES_URL}"))
    info(dim("Examples: h-1b-regular, h-4-regular, f-1-regular, b1b2-general-regular"))
    raw = ask(
        "Visa type(s) to watch, comma-separated",
        default=cfg.get("visaTypes") or "h-1b-regular",
        env_var="VISA_TYPES",
        validate=lambda v: (
            ""
            if all(re.fullmatch(r"[a-z0-9-]+", s.strip()) for s in v.split(","))
            else "Use page names like h-1b-regular"
        ),
    )
    types = [s.strip() for s in raw.split(",") if s.strip()]

    _, listing = http("GET", TYPES_URL, headers=UA, service="checkvisaslots.com")
    known = list(dict.fromkeys(re.findall(r"latest-us-visa-availability/([a-z0-9-]+)/", listing)))
    for slug in types:
        if known and slug not in known:
            word = slug.split("-")[0]
            near = [k for k in known if k.startswith(word)][:6]
            suggest = f" Did you mean: {', '.join(near)}?" if near else ""
            die(f'"{slug}" isn\'t a visa type on checkvisaslots.{suggest} Full list: {TYPES_URL}')

    posts = set()
    for slug in types:
        status, html = http("GET", page_url(slug), headers=UA, service="checkvisaslots.com")
        if not 200 <= status < 300:
            die(f'"{slug}" isn\'t a page on checkvisaslots (HTTP {status}). Pick a name from {TYPES_URL}')
        try:
            rows = parse_slots(html)
        except ValueError as e:
            die(f'Couldn\'t read the "{slug}" page: {e}')
        posts.update(r["loc"] for r in rows)
        ok(f"{slug}: {len(rows)} posts listed right now")
    if posts:
        info(dim(f"Posts: {', '.join(sorted(posts))}"))

    watch_raw = ask(
        'Posts to watch, comma-separated ("all" = every post)',
        default=cfg.get("watch") or "all",
        env_var="WATCH",
        validate=lambda v: (
            "" if re.fullmatch(r"[A-Za-z ,]+", v) else "Use post names like HYDERABAD, CHENNAI VAC, or all"
        ),
    )
    if re.fullmatch(r"all", watch_raw.strip(), re.I):
        watch = ""
    else:
        watch = ",".join(s.strip().upper() for s in watch_raw.split(",") if s.strip())
    for p in watch.split(",") if watch else []:
        if posts and p not in posts:
            warn(f"{p} isn't on the page right now. Keeping it anyway, in case it shows up later.")

    saved_gap = cfg.get("repeatGap")
    repeat_gap = ask(
        "Minutes before the same post can ring you again (0 = ring on every report)",
        default=_num_str(10 if saved_gap is None else saved_gap),
        env_var="REPEAT_GAP_MIN",
        validate=lambda v: "" if re.fullmatch(r"[0-9]+", v) and int(v) <= 1440 else "A whole number from 0 to 1440",
    )
    return {"visaTypes": ",".join(types), "watch": watch, "repeatGap": int(repeat_gap)}


# ---------- deploy ----------
def ensure_kv(client: cf.Client, cfg: dict) -> str:
    title = f"{cfg['workerName']}-state"

    def find(lst):
        lst = [n for n in lst if isinstance(n, dict)]
        return next((n for n in lst if n.get("id") == cfg.get("kvId")), None) or next(
            (n for n in lst if n.get("title") == title or str(n.get("title", "")).endswith(f"-{title}")), None
        )

    try:
        ns = find(client.kv_list())
    except cf.ApiError as e:
        die(f"Couldn't list your Cloudflare storage:\n{e}")
    if ns:
        ok(f"Storage ready ({ns.get('title')})")
        return ns["id"]
    try:
        ns_id = client.kv_create(title)
    except cf.ApiError as e:
        die(f"Couldn't create storage on Cloudflare:\n{e}")
    ok(f"Created storage ({title})")
    return ns_id


def redact(text: str, secrets) -> str:
    for v in (secrets or {}).values():
        if v:
            text = text.replace(str(v), "***")
    return text


def deploy(client: cf.Client, cfg: dict, secrets) -> None:
    """Uploads the Python Worker (secrets only in the HTTPS body), sets the cron, turns off workers.dev."""
    try:
        content_type, body = cf.build_upload(cfg, secrets, ROOT)
    except FileNotFoundError as e:
        die(f"{e.filename} is missing, so there's nothing to deploy. Download the project again.")
    name = cfg["workerName"]
    try:
        client.upload_script(name, content_type, body)
        client.set_schedules(name, [cf.CRON])
        client.set_workers_dev(name, enabled=False)
    except (cf.ApiError, cf.Unreachable) as e:
        die(f"Deploy failed:\n{redact(str(e), secrets)}")


def read_state(client: cf.Client, cfg: dict):
    try:
        raw = client.kv_get(cfg["kvId"], "state")
    except (cf.ApiError, cf.Unreachable):
        return None
    if not raw:
        return None
    try:
        st = json.loads(raw)
    except ValueError:
        return None
    return st if isinstance(st, dict) else None


def request_test(client: cf.Client, cfg: dict, *, call: bool = False, message: bool = False) -> None:
    """Asks the deployed worker to ring you and/or message you on its next run, then waits for the result."""
    test_id = str(uuid.uuid4())
    req = json.dumps({"id": test_id, "call": call, "message": message}, separators=(",", ":"))
    try:
        client.kv_put(cfg["kvId"], "test", req)
    except cf.ApiError as e:
        die(f"Couldn't ask the worker for a test:\n{e}")
    info("Waiting for the worker's next run. Usually under a minute, but a brand-new")
    info("schedule can take up to 15 minutes to start on Cloudflare. Ctrl-C is safe: the test still happens.")
    start = time.monotonic()
    last_note = 0
    while time.monotonic() - start < 17 * 60:
        time.sleep(15)
        st = read_state(client, cfg)
        t = (st or {}).get("lastTest")
        if isinstance(t, dict) and t.get("id") == test_id:
            m = t.get("message")
            if isinstance(m, dict):
                if m.get("ok"):
                    ok(green(f"Test message sent to {describe_notify(cfg)}."))
                else:
                    warn(f"The test message failed: {m.get('error')}. Run setup again to pick another channel.")
            c = t.get("call")
            if isinstance(c, dict):
                if not c.get("ok"):
                    die(f"The worker ran, but Twilio refused the call: {c.get('error')}")
                ok(green("Twilio accepted the call. Your phone should be ringing."))
                if cfg.get("trial"):
                    info(dim("Trial accounts play a short Twilio message first. Press any key to hear the alert."))
            return
        mins = int((time.monotonic() - start) // 60)
        if mins > last_note:
            last_note = mins
            info(dim(f"...still waiting ({mins} min)"))
    die(f"The worker didn't pick up the test within 17 minutes. Run `{CLI} logs` to watch it live.")


# ---------- commands ----------
COMMANDS_HELP = [
    ("status", "is it running, last alert, latest sightings"),
    ("test-call", "ring your phone once"),
    ("test-message", "send one error-channel test message"),
    ("logs", "watch it live"),
    ("setup", "change any setting"),
    ("remove", "stop and delete everything"),
]


def setup() -> None:
    cfg = load_config()
    _out(f"\n{bold('Visa slot caller setup')} {dim('(Ctrl-C quits at any point; nothing is deployed until step 5)')}")

    step(1, "Cloudflare (runs the watcher 24/7, free)")
    client = connect_cloudflare(cfg)
    cfg["accountId"] = client.account_id

    step(2, "Twilio (places the calls)")
    tw = None
    env_twilio = os.environ.get("TWILIO_SID") or os.environ.get("TWILIO_TOKEN")
    if (
        cfg.get("deployed")
        and cfg.get("twilioSid")
        and not env_twilio
        and confirm(
            f"Keep the Twilio details already saved (calls {cfg.get('toNumber')} from {cfg.get('fromNumber')})?"
        )
    ):
        ok("Keeping the saved Twilio details")
    else:
        tw = connect_twilio(cfg)
        cfg.update({"twilioSid": tw["sid"], "fromNumber": tw["from"], "toNumber": tw["to"], "trial": tw["trial"]})

    step(3, "Error messages")
    msg_secrets = {}
    if (
        cfg.get("deployed")
        and cfg.get("notify")
        and not os.environ.get("NOTIFY")
        and not (tw and cfg.get("notify") == "sms")
        and confirm(f"Keep error messages going to {describe_notify(cfg)}?")
    ):
        ok(f"Error messages still go to {describe_notify(cfg)}")
    else:
        m = choose_messages(cfg, tw)
        cfg["notify"] = m["notify"]
        msg_secrets = m["secrets"]

    step(4, "What to watch")
    cfg.update(choose_watch(cfg))

    step(5, "Deploy")
    cfg["workerName"] = os.environ.get("WORKER_NAME") or cfg.get("workerName") or "h1b-slot-caller"
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,62}", cfg["workerName"]):
        die("The worker name can only use lowercase letters, numbers, - and _ (up to 63), like h1b-slot-caller.")
    low = os.environ.get("LOW_BALANCE") or cfg.get("lowBalance") or 3
    try:
        low = float(low)
    except (TypeError, ValueError):
        die(f"$LOW_BALANCE must be a number, like 3 (got {low!r}).")
    if low != low or low in (float("inf"), float("-inf")):
        die("$LOW_BALANCE must be a number, like 3.")
    cfg["lowBalance"] = int(low) if low.is_integer() else low
    info(f"Worker:   {cfg['workerName']} on Cloudflare, checking every minute")
    info(f"Watching: {cfg['visaTypes']} · posts: {cfg['watch'] or 'all'}")
    info(
        f"Calls:    {cfg.get('toNumber')} from {cfg.get('fromNumber')}, at most once per post every {cfg['repeatGap']} min"
    )
    info(f"Errors:   {describe_notify(cfg)}")
    if not confirm("Deploy now?"):
        die("Stopped before deploying. Nothing was deployed.")
    cfg["kvId"] = ensure_kv(client, cfg)
    save_config(cfg)
    secrets = {}
    if tw:
        secrets.update(
            {"TWILIO_SID": tw["sid"], "TWILIO_TOKEN": tw["token"], "TWILIO_FROM": tw["from"], "TO_NUMBER": tw["to"]}
        )
    secrets.update(msg_secrets)
    deploy(client, cfg, secrets or None)
    cfg["deployed"] = True
    save_config(cfg)
    ok(green("Worker deployed. It checks every minute, 24/7, even with this computer off."))

    step(6, "Test")
    with_msg = cfg["notify"] != "none"
    if confirm(f"Have the deployed worker ring your phone{' and send a test message' if with_msg else ''}?"):
        request_test(client, cfg, call=True, message=with_msg)

    _out(f'\n{bold("Done.")} Save {cfg.get("fromNumber")} in your contacts as "Visa slot alert" and mark it a')
    _out("favorite, so the call gets through Do Not Disturb or Focus at night.")
    _out()
    for cmd, desc in COMMANDS_HELP:
        _out(dim(f"  {CLI} {cmd:<13} {desc}"))
    _out()


def require_setup() -> dict:
    cfg = load_config()
    if not cfg.get("deployed") or not cfg.get("kvId"):
        die(f"Not set up yet. Run `{CLI} setup` first.")
    cfg.setdefault("workerName", "h1b-slot-caller")
    return cfg


def status() -> None:
    cfg = require_setup()
    client = connect_cloudflare(cfg, quiet=True)
    _out(f"\n{bold(cfg['workerName'])} {dim(f'(Cloudflare account {client.account_id})')}")
    info(
        f"Watching {cfg.get('visaTypes')} · posts: {cfg.get('watch') or 'all'} · calls {cfg.get('toNumber')} "
        f"at most once per post every {cfg.get('repeatGap')} min"
    )
    info(f"Error messages go to {describe_notify(cfg)}")
    st = read_state(client, cfg)
    if not st:
        warn("No check-in yet. A brand-new schedule can take up to 15 minutes to start.")
        return
    last_saved = st.get("lastSaved")
    if (now_ms() - parse_iso(last_saved)) / 60e3 > 45:
        warn(f"Last check-in {ago(last_saved)}. It may have stopped: run `{CLI} logs`.")
    else:
        ok(f"Running {dim(f'(last check-in {ago(last_saved)}; it checks in every 30 min)')}")
    if st.get("fails"):
        warn(f"{st['fails']} failed checks in a row")
    last_alert = st.get("lastAlert")
    info(
        f"Last alert: {f'{ago(last_alert[:24])}: {last_alert[25:]}' if isinstance(last_alert, str) and last_alert else 'none yet'}"
    )
    t = st.get("lastTest")

    def res(r):
        return "ok" if r.get("ok") else f"failed: {r.get('error')}"

    if isinstance(t, dict):
        call = f", call {res(t['call'])}" if isinstance(t.get("call"), dict) else ""
        msg = f", message {res(t['message'])}" if isinstance(t.get("message"), dict) else ""
        info(f"Last test: {ago(t.get('at'))}{call}{msg}")
    if st.get("balance"):
        low = cfg.get("lowBalance")
        info(
            f"Twilio credit: {st['balance']} {dim(f'(you get a message below {_num_str(3 if low is None else low)})')}"
        )
    if isinstance(st.get("lastError"), str) and st["lastError"]:
        info(f"Last error: {ago(st['lastError'][:24])}: {st['lastError'][25:]}")
    if isinstance(st.get("lastNotifyError"), str) and st["lastNotifyError"]:
        e = st["lastNotifyError"]
        warn(f"Last message that failed to send: {ago(e[:24])}: {e[25:]}")
    seen = st.get("seen") if isinstance(st.get("seen"), dict) else {}
    latest = sorted(seen.items(), key=lambda kv: str(kv[1]), reverse=True)[:8]
    if latest:
        info(bold("\n  Latest sightings"))
        for key, when in latest:
            slug, _, loc = str(key).partition("|")
            info(f"{loc.ljust(16)} {dim(slug.ljust(14))} {ago(str(when).replace(' ', 'T', 1) + 'Z')}")
    _out()


def test_call_cmd() -> None:
    cfg = require_setup()
    client = connect_cloudflare(cfg, quiet=True)
    request_test(client, cfg, call=True)


def test_message_cmd() -> None:
    cfg = require_setup()
    if cfg.get("notify") == "none":
        die(f"Error messages are off. Run `{CLI} setup` to pick a channel.")
    client = connect_cloudflare(cfg, quiet=True)
    request_test(client, cfg, message=True)


# ---------- live logs ----------
_CTRL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def _esc(value) -> str:
    """Terminal controls from log text are shown escaped, never run."""
    return _CTRL.sub(lambda m: f"\\u{ord(m.group(0)):04x}", str(value))


def _when(ms) -> str:
    try:
        return datetime.fromtimestamp(float(ms) / 1000).strftime("%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError, OverflowError, OSError):
        return "?"


OUTCOMES = {
    "ok": "Ok",
    "canceled": "Canceled",
    "exceededCpu": "Exceeded CPU Limit",
    "exceededMemory": "Exceeded Memory Limit",
    "exception": "Exception Thrown",
}


FREE_CPU_MS = 10  # the Workers free plan's CPU limit per run


def _ms(v):
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    return int(v) if float(v).is_integer() else round(v, 1)


def _timing(ev: dict) -> str:
    """ " · CPU 3 ms, wall 412 ms" when the event carries cpuTime / wallTime."""
    cpu, wall = _ms(ev.get("cpuTime")), _ms(ev.get("wallTime"))
    bits = []
    if cpu is not None:
        text = f"CPU {cpu} ms"
        bits.append(yellow(f"{text} (free plan limit: {FREE_CPU_MS} ms)") if cpu >= FREE_CPU_MS else text)
    if wall is not None:
        bits.append(f"wall {wall} ms")
    return f" · {', '.join(bits)}" if bits else ""


def format_tail_event(ev: dict) -> list:
    """One trace-v1 event -> lines: time, trigger, outcome and CPU time, then console output, then exceptions."""
    event = ev.get("event") if isinstance(ev.get("event"), dict) else {}
    outcome = OUTCOMES.get(ev.get("outcome"), "Unknown")
    outcome = (green(outcome) if outcome == "Ok" else red(outcome)) + _timing(ev)
    if "cron" in event:
        head = f'{_when(event.get("scheduledTime"))}  cron "{_esc(event.get("cron"))}" - {outcome}'
    elif "request" in event and isinstance(event.get("request"), dict):
        r = event["request"]
        head = f"{_when(ev.get('eventTimestamp'))}  {_esc(str(r.get('method', '')).upper())} {_esc(r.get('url', ''))} - {outcome}"
    elif event.get("type") in ("overload", "overload-stop") and "message" in event:
        return [yellow(_esc(event["message"]))]
    else:
        head = f"{_when(ev.get('eventTimestamp'))}  event - {outcome}"
    lines = [head]
    for log in ev.get("logs") or []:
        if not isinstance(log, dict):
            continue
        parts = log.get("message")
        parts = parts if isinstance(parts, list) else [parts]
        text = " ".join(p if isinstance(p, str) else json.dumps(p, ensure_ascii=False) for p in parts)
        level = str(log.get("level") or "log")
        line = f"  ({_esc(level)}) {_esc(text)}"
        lines.append(red(line) if level == "error" else line)
    for exc in ev.get("exceptions") or []:
        if not isinstance(exc, dict):
            continue
        msg = exc.get("message")
        msg = msg if isinstance(msg, str) else json.dumps(msg, ensure_ascii=False)
        lines.append(red(f"  {_esc(exc.get('name') or 'Error')}: {_esc(msg)}"))
        if exc.get("stack"):
            lines += [f"    {_esc(s)}" for s in str(exc["stack"]).splitlines()]
    return lines


RECONNECT_BACKOFF = (1, 2, 4, 8, 16)  # seconds


def _raise_interrupt(*_):
    raise KeyboardInterrupt


def logs() -> None:
    cfg = require_setup()
    client = connect_cloudflare(cfg, quiet=True)
    name = cfg["workerName"]
    info(dim("Showing live logs. A run appears every minute. Ctrl-C to stop."))
    try:
        signal.signal(signal.SIGTERM, _raise_interrupt)  # so the tail gets deleted on kill too
    except (ValueError, OSError, AttributeError):
        pass
    attempt = 0
    connected_once = False
    try:
        while True:
            tail = cf.Tail(client, name)
            try:
                try:
                    tail.open()
                except cf.ApiError as e:
                    if not connected_once:
                        die(f"Couldn't start live logs:\n{e}")
                    raise cf.TailLost(e.detail) from None
                except (cf.Unreachable, cf.WebSocketError, OSError) as e:
                    raise cf.TailLost(str(e) or type(e).__name__) from None
                info(f"{'Reconnected to' if connected_once else 'Connected to'} {name}, waiting for logs...")
                connected_once, attempt = True, 0
                for ev in tail.events():
                    for line in format_tail_event(ev):
                        _out(line)
                info(f"Cloudflare ended the live log session. Run `{CLI} logs` again to keep watching.")
                return
            except cf.TailLost as e:
                attempt += 1
                if attempt > len(RECONNECT_BACKOFF):
                    die(
                        f"Lost the live log connection ({e}) {len(RECONNECT_BACKOFF)} times in a row. Run `{CLI} logs` again."
                    )
                delay = RECONNECT_BACKOFF[attempt - 1]
                warn(
                    f"Live log connection lost ({e}). Reconnecting (attempt {attempt} of {len(RECONNECT_BACKOFF)}) in {delay}s..."
                )
                tail.close()
                time.sleep(delay)
            finally:
                tail.close()
    except KeyboardInterrupt:
        _out()
        info("Stopped watching.")


def remove() -> None:
    cfg = require_setup()
    client = connect_cloudflare(cfg, quiet=True)
    if not confirm(f"Delete {cfg['workerName']} and its storage? Calls stop right away.", False):
        info("Nothing deleted.")
        return
    try:
        client.delete_script(cfg["workerName"])
    except cf.ApiError as e:
        if e.status != 404:
            die(f"Cloudflare didn't delete the worker. Nothing else was removed.\n{e}")
        warn(f"{cfg['workerName']} was already gone from Cloudflare.")
    except cf.Unreachable as e:
        die(f"Couldn't reach Cloudflare, so nothing was deleted: {e}")
    try:
        client.kv_delete(cfg["kvId"])
    except (cf.ApiError, cf.Unreachable) as e:
        warn(f"Worker deleted, but its storage wasn't:\n{e}")
    try:
        CONFIG_FILE.unlink()
    except OSError:
        pass
    if delete_saved_token():
        ok("Removed the Cloudflare token saved on this computer")
    ok("Deleted. No more calls. Your Twilio account is untouched; close it at console.twilio.com if you're done.")


def help_cmd() -> None:
    rows = [
        ("setup", "connect Cloudflare + Twilio, deploy, test call"),
        ("status", "is it running, last alert, latest sightings"),
        ("test-call", "ring your phone once"),
        ("test-message", "send one test error message"),
        ("logs", "watch it live"),
        ("remove", "stop and delete everything"),
    ]
    _out()
    _out(f"{bold('Visa slot caller')}: phones you when checkvisaslots.com reports a new US visa slot.")
    _out()
    for cmd, desc in rows:
        _out(f"  {CLI} {cmd:<13} {desc}")
    _out(
        """
Add --yes to skip confirmations. Every prompt can also come from an
environment variable: CLOUDFLARE_API_TOKEN, CLOUDFLARE_ACCOUNT_ID, TWILIO_SID,
TWILIO_TOKEN, TWILIO_FROM, TO_NUMBER, NOTIFY (sms|telegram|ntfy|none),
TELEGRAM_TOKEN, TELEGRAM_CHAT_ID, NTFY_TOPIC, VISA_TYPES, WATCH, REPEAT_GAP_MIN,
LOW_BALANCE, WORKER_NAME.
"""
    )


COMMANDS = {
    "setup": setup,
    "status": status,
    "test-call": test_call_cmd,
    "test-message": test_message_cmd,
    "logs": logs,
    "remove": remove,
    "help": help_cmd,
}


def _isatty(stream) -> bool:
    try:
        return bool(stream and stream.isatty())
    except (AttributeError, ValueError, OSError):
        return False


def _prepare_streams() -> None:
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(errors="replace")  # a non-UTF-8 console shows "?" instead of crashing on ✓
        except (AttributeError, ValueError):
            pass
    if os.name == "nt" and _isatty(sys.stdout):
        try:  # let the Windows console show colors
            import ctypes

            k = ctypes.windll.kernel32
            h = k.GetStdHandle(-11)
            mode = ctypes.c_uint32()
            if k.GetConsoleMode(h, ctypes.byref(mode)):
                k.SetConsoleMode(h, mode.value | 0x0004)
        except Exception:  # noqa: BLE001 - colors are optional
            pass


def main(argv=None) -> None:
    global YES, TTY
    argv = sys.argv[1:] if argv is None else list(argv)
    _prepare_streams()
    YES = "--yes" in argv or "-y" in argv
    TTY = _isatty(sys.stdin) and _isatty(sys.stdout)
    cmd = next((a for a in argv if not a.startswith("-")), "help")
    try:
        if sys.version_info < (3, 9):  # noqa: UP036 - the `slotwatch` entry point skips __main__'s check
            die(
                f"Python 3.9 or newer is needed (you have {sys.version.split()[0]}). Get it from https://www.python.org/downloads/"
            )
        COMMANDS.get(cmd, help_cmd)()
    except Abort as e:
        sys.stdout.flush()
        print(f"\n  {red('✗')} {e}\n", file=sys.stderr, flush=True)
        sys.exit(1)
    except cf.ApiError as e:
        sys.stdout.flush()
        print(f"\n  {red('✗')} Cloudflare refused a request: {e}\n", file=sys.stderr, flush=True)
        sys.exit(1)
    except cf.Unreachable as e:
        sys.stdout.flush()
        print(f"\n  {red('✗')} Couldn't reach Cloudflare: {e}\n", file=sys.stderr, flush=True)
        sys.exit(1)
    except KeyboardInterrupt:
        print(flush=True)
        sys.exit(130)
    sys.exit(0)


if __name__ == "__main__":
    main()
