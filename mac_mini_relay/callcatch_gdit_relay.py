#!/usr/bin/env python3
"""CallCatch GDIT notice relay on the Mac mini (Rule 7: mail leaves only through Proton Bridge there).

One HTTPS endpoint, POST /v1/gdit-notice, called only by the CallCatch add-on on the Home Assistant host.

Order of checks for every connection and request (all fail closed):
  1. source IPv4 must be on the allowlist (the HA host), checked BEFORE the TLS handshake;
  2. TLS 1.2+ with the relay's own self-signed certificate (the add-on pins its SHA-256);
  3. global lockout after repeated bad tokens;
  4. bearer token compared in constant time BEFORE the path, headers or body are read;
  5. exact path, JSON content type, body of at most 16 KB, exact key set {ref, to, subject, text, html};
  6. "to" must equal the one GDIT address pinned in this file;
  7. the exact CallCatch 0.9.8 notice shape (no synopsis), rebuilt here and compared byte for byte;
  8. Idempotency-Key "callcatch-gdit-<ref>", remembered for 48 hours (a repeat sends nothing);
  9. send caps (per hour, per day);
 10. Proton Bridge SMTP on 127.0.0.1 only, STARTTLS, Bridge certificate SHA-256 pinned BEFORE login.

Logs carry the time, the CallCatch ref, the HTTP status and a short code.  Never a subject, body,
name, number, token or address.  Python 3.9 standard library only (macOS /usr/bin/python3).
"""
from __future__ import annotations

import hashlib
import hmac
import html as htmlmod
import ipaddress
import json
import logging
import logging.handlers
import os
import re
import smtplib
import socketserver
import ssl
import stat
import sys
import threading
import time
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid
from http.server import BaseHTTPRequestHandler

VERSION = "1.0.0"
PINNED_TO = "bryson.carter@gdit.com"
PROTON_RE = re.compile(r"^[A-Za-z0-9._+\-]{1,64}@(proton\.me|protonmail\.com)$")
FROM_NAME = "Bryson Carter"
PATH = "/v1/gdit-notice"
BRIDGE_HOST = "127.0.0.1"
BODY_MAX = 16 * 1024
SUBJECT_MAX = 140
REF_RE = re.compile(r"^CC-[A-Z0-9]{5}$")
TOKEN_RE = re.compile(r"^[A-Za-z0-9._~\-]{32,128}$")
PIN_RE = re.compile(r"^[0-9a-f]{64}$")
KEYS = frozenset({"ref", "to", "subject", "text", "html"})
GDIT_NOTE = "Missed call. Details are in CallCatch at home."
LABEL_OK = re.compile(r"^[A-Za-z][A-Za-z .'\-]{0,38}[A-Za-z.]$")
TEXT_RE = re.compile(
    r"(?P<prefix>TEST: )?Call from (?P<label>[^\n]{1,60})\n\n"
    r"Callback: (?P<num>\(\d{3}\) \d{3}-\d{4}|not provided)\n\n"
    r"Time: (?P<when>[A-Za-z]{3} [A-Za-z]{3} \d{1,2}, [0-2]\d:[0-5]\d ET)\n\n"
    r"Voicemail left: (?P<left>Yes|No)\n\n" + re.escape(GDIT_NOTE)
)
SEND_PER_HOUR = 10
SEND_PER_DAY = 30
AUTH_FAIL_MAX = 5
AUTH_WINDOW_S = 600
LOCKOUT_S = 600
IDEM_KEEP_S = 48 * 3600
INFLIGHT_S = 120
MAX_CONN = 4
HANDSHAKE_S = 10
REQUEST_S = 15

log = logging.getLogger("callcatch-gdit-relay")


# ------------------------------------------------------------------ the notice shape --
def gdit_html(label: str, number: str, when: str, left: str, prefix: str = "") -> str:
    """Byte-for-byte copy of CallCatch notify_render.gdit_html (a CI test keeps them equal)."""
    safe_label_h, safe_left, safe_when, safe_number = (htmlmod.escape(x) for x in (label, left, when, number))
    return (
        '<!DOCTYPE html><html><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1"></head>'
        '<body style="margin:0;background:#ffffff;color:#111111;'
        "font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif\">"
        '<div style="max-width:520px;margin:0 auto;padding:24px 18px">'
        f'<p style="margin:0 0 14px;font-size:16px;line-height:1.45">{prefix}Call from {safe_label_h}</p>'
        f'<p style="margin:0 0 14px;font-size:16px;line-height:1.45">Callback: {safe_number}</p>'
        f'<p style="margin:0 0 14px;font-size:16px;line-height:1.45">Time: {safe_when}</p>'
        f'<p style="margin:0 0 14px;font-size:16px;line-height:1.45">Voicemail left: {safe_left}</p>'
        f'<p style="margin:0;font-size:16px;line-height:1.45">{htmlmod.escape(GDIT_NOTE)}</p>'
        "</div></body></html>"
    )


def label_ok(label: str) -> bool:
    """"unknown caller", "Family member", or a plain name (letters, spaces, . ' -, at most 4 words).

    The add-on only puts a contacts or carrier caller-ID name here (0.9.8); the relay cannot see the
    source, so it enforces the name's form: no digits, no punctuation that could carry a sentence."""
    if label in ("unknown caller", "Family member"):
        return True
    return bool(LABEL_OK.fullmatch(label)) and len(label.split()) <= 4 and "  " not in label


def over_cap(data: dict, now: float, per_hour: int, per_day: int, inflight_s: float) -> bool:
    """L-2: sends still in flight count toward both caps, so parallel requests cannot overshoot."""
    inflight = sum(1 for v in data["keys"].values()
                   if v.get("status") == "sending" and now - float(v.get("at") or 0) < inflight_s)
    hour = len([t for t in data["sends"] if now - t < 3600])
    return hour + inflight >= per_hour or len(data["sends"]) + inflight >= per_day


def notice_shape_ok(subject: str, text: str, body_html: str) -> str:
    """"" when the notice is exactly the CallCatch shape, else a short reason code."""
    if not isinstance(subject, str) or not isinstance(text, str) or not isinstance(body_html, str):
        return "bad-types"
    if not subject or len(subject) > SUBJECT_MAX or "\r" in subject or "\n" in subject:
        return "bad-subject"
    m = TEXT_RE.fullmatch(text)
    if not m:
        return "bad-text"
    label, num, when, left = m.group("label"), m.group("num"), m.group("when"), m.group("left")
    prefix = m.group("prefix") or ""
    if not label_ok(label):
        return "bad-label"
    if label == "Family member" and num != "not provided":
        return "family-number"
    if num != "not provided" and (num[1] in "01" or num[6] in "01"):
        return "bad-number"
    if not re.fullmatch(re.escape(prefix) + r"Call from " + re.escape(label) + r" at [0-2]\d:[0-5]\d ET", subject):
        return "bad-subject"
    if body_html != gdit_html(label, num, when, left, prefix):
        return "bad-html"
    low = body_html.lower()
    if "href=" in low or "http:" in low or "https:" in low or "tel:" in low or "@" in body_html:
        return "bad-html"
    return ""


# ------------------------------------------------------------------ config --
def _private_file(path: str) -> bool:
    try:
        st = os.stat(path)
    except OSError:
        return False
    return stat.S_ISREG(st.st_mode) and not (st.st_mode & 0o077)


def parse_from(data: dict) -> str:
    """F-1: the From address comes from config.json on the Mac mini, never from the public source."""
    addr = str(data.get("from_addr") or "").strip().lower()
    if not PROTON_RE.fullmatch(addr):
        raise ValueError("from_addr must be the Proton Bridge address")
    return addr


def check_bind(raw: str) -> str:
    ip = ipaddress.ip_address(str(raw or "").strip())
    if ip.version != 4 or not ip.is_private or ip.is_loopback or ip.is_unspecified or ip.is_link_local:
        raise ValueError("bind must be one private LAN IPv4 address")
    return str(ip)


def parse_allow(items) -> frozenset:
    out = set()
    for part in items or []:
        ip = ipaddress.ip_address(str(part).strip())
        if ip.version != 4 or not ip.is_private or ip.is_loopback or ip.is_unspecified:
            raise ValueError("allowlist must be private LAN IPv4 addresses")
        out.add(str(ip))
    if not out:
        raise ValueError("empty allowlist")
    return frozenset(out)


def read_env_file(path: str) -> dict:
    out = {}
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.replace("export ", "").strip()
            out[key] = value.strip().strip('"').strip("'")
    return out


class Config:
    def __init__(self, data: dict):
        self.from_addr = parse_from(data)
        self.bind = check_bind(data.get("bind"))
        self.port = int(data.get("port") or 8443)
        if not 1024 <= self.port <= 65535:
            raise ValueError("port")
        self.allow = parse_allow(data.get("allow"))
        self.cert = str(data["cert"])
        self.key = str(data["key"])
        self.token_file = str(data["token_file"])
        self.bridge_port = int(data.get("bridge_port") or 1025)
        self.bridge_pin = str(data.get("bridge_pin") or "").replace(":", "").lower()
        if not PIN_RE.fullmatch(self.bridge_pin):
            raise ValueError("bridge_pin")
        self.bridge_env = str(data["bridge_env"])
        self.state_file = str(data["state_file"])
        self.log_file = str(data.get("log_file") or "")
        for path in (self.key, self.token_file, self.bridge_env):
            if not _private_file(path):
                raise ValueError("secret files must exist and be mode 600")
        with open(self.token_file, encoding="utf-8") as fh:
            token = fh.read().strip()
        if not TOKEN_RE.fullmatch(token):
            raise ValueError("token")
        self.token = token.encode("ascii")

    def bridge_credentials(self) -> tuple:
        env = read_env_file(self.bridge_env)
        return env.get("PROTON_BRIDGE_USER", ""), env.get("PROTON_BRIDGE_PASS", "")


# ------------------------------------------------------------------ Bridge SMTP --
def send_via_bridge(cfg, subject: str, text: str, body_html: str) -> tuple:
    """(ok, code).  Bridge on loopback only; the Bridge certificate pin is checked before login."""
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE  # self-signed Bridge certificate: trust is the exact SHA-256 pin below
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    try:
        with smtplib.SMTP(BRIDGE_HOST, cfg.bridge_port, timeout=20) as smtp:
            smtp.ehlo()
            if not smtp.has_extn("starttls"):
                return False, "bridge-no-starttls"
            smtp.starttls(context=ctx)
            der = smtp.sock.getpeercert(binary_form=True) if smtp.sock else b""
            if not der or not hmac.compare_digest(hashlib.sha256(der).hexdigest(), cfg.bridge_pin):
                return False, "bridge-pin"
            smtp.ehlo()
            user, password = cfg.bridge_credentials()
            if not user or not password:
                return False, "bridge-credentials"
            smtp.login(user, password)
            msg = EmailMessage()
            msg["From"] = formataddr((FROM_NAME, cfg.from_addr))
            msg["To"] = PINNED_TO
            msg["Subject"] = subject
            msg["Date"] = formatdate(localtime=True)
            msg["Message-ID"] = make_msgid(domain="protonmail.com")
            msg.set_content(text)
            msg.add_alternative(body_html, subtype="html")
            refused = smtp.send_message(msg, from_addr=cfg.from_addr, to_addrs=[PINNED_TO])
            if refused:
                return False, "bridge-refused"
    except smtplib.SMTPAuthenticationError:
        return False, "bridge-auth"
    except (smtplib.SMTPException, OSError, ssl.SSLError) as exc:
        return False, ("bridge-" + type(exc).__name__.lower())[:40]
    return True, "sent"


# ------------------------------------------------------------------ the relay core --
class Relay:
    """Everything except the sockets, so it can be tested without a network."""

    def __init__(self, token: bytes, state_file: str, sender, clock=time.time):
        self.token = token
        self.state_file = state_file
        self.sender = sender
        self.clock = clock
        self.lock = threading.Lock()
        self.fails = []
        self.locked_until = 0.0

    # auth ---------------------------------------------------------------
    def locked(self) -> bool:
        with self.lock:
            return self.clock() < self.locked_until

    def token_ok(self, header: str) -> bool:
        presented = b""
        if isinstance(header, str) and header.startswith("Bearer "):
            presented = header[7:].strip().encode("utf-8", "replace")
        ok = hmac.compare_digest(hashlib.sha256(presented).digest(), hashlib.sha256(self.token).digest())
        if not ok:
            with self.lock:
                now = self.clock()
                self.fails = [t for t in self.fails if now - t < AUTH_WINDOW_S] + [now]
                if len(self.fails) >= AUTH_FAIL_MAX:
                    self.locked_until = now + LOCKOUT_S
                    self.fails = []
        return ok

    # state --------------------------------------------------------------
    def _load(self) -> dict:
        try:
            with open(self.state_file, encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            data = {}
        if not isinstance(data, dict):
            data = {}
        data.setdefault("keys", {})
        data.setdefault("sends", [])
        now = self.clock()
        data["keys"] = {k: v for k, v in data["keys"].items() if now - float(v.get("at") or 0) < IDEM_KEEP_S}
        data["sends"] = [t for t in data["sends"] if now - float(t) < 86400]
        return data

    def _save(self, data: dict) -> None:
        tmp = self.state_file + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        os.replace(tmp, self.state_file)

    # request ------------------------------------------------------------
    def handle(self, raw: bytes, idem_key: str) -> tuple:
        """(http status, code, ref).  Called only after the token passed."""
        try:
            body = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return 400, "bad-json", "-"
        if not isinstance(body, dict) or set(body) != KEYS:
            return 400, "bad-keys", "-"
        ref = body.get("ref")
        if not isinstance(ref, str) or not REF_RE.fullmatch(ref):
            return 400, "bad-ref", "-"
        if body.get("to") != [PINNED_TO]:
            return 403, "wrong-recipient", ref
        if idem_key != f"callcatch-gdit-{ref}":
            return 400, "bad-idempotency-key", ref
        reason = notice_shape_ok(body.get("subject"), body.get("text"), body.get("html"))
        if reason:
            return 422, reason, ref
        key = hashlib.sha256(idem_key.encode()).hexdigest()
        digest = hashlib.sha256(raw).hexdigest()
        with self.lock:
            data = self._load()
            seen = data["keys"].get(key)
            now = self.clock()
            if seen and seen.get("status") == "sent":
                return 200, "duplicate", ref
            if seen and seen.get("status") == "sending" and now - float(seen.get("at") or 0) < INFLIGHT_S:
                return 409, "in-flight", ref
            # A "sending" mark older than INFLIGHT_S means the relay died mid-send: send again
            # (at least once).  A duplicate work notice is harmless; a lost one is not.
            if over_cap(data, now, SEND_PER_HOUR, SEND_PER_DAY, INFLIGHT_S):
                return 429, "rate-limited", ref
            data["keys"][key] = {"status": "sending", "at": now, "body": digest}
            self._save(data)
        try:
            ok, code = self.sender(body["subject"], body["text"], body["html"])
        except Exception as exc:  # noqa: BLE001 - R-I1: release the in-flight slot, then fail closed
            with self.lock:
                data = self._load()
                data["keys"].pop(key, None)
                self._save(data)
            return 502, "send-error-" + type(exc).__name__, ref
        with self.lock:
            data = self._load()
            if ok:
                data["keys"][key] = {"status": "sent", "at": self.clock(), "body": digest}
                data["sends"].append(self.clock())
            else:
                data["keys"].pop(key, None)
            self._save(data)
        return (200, "sent", ref) if ok else (502, code, ref)


# ------------------------------------------------------------------ HTTP over TLS --
class Handler(BaseHTTPRequestHandler):
    server_version = "relay"
    sys_version = ""
    protocol_version = "HTTP/1.1"

    def log_message(self, *_args) -> None:  # the default logs the request line; we log codes only
        return

    def _reply(self, status: int, code: str, ref: str = "-") -> None:
        payload = json.dumps({"status": code}).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(payload)
        self.close_connection = True
        log.info("ref=%s status=%s code=%s", ref if REF_RE.fullmatch(ref or "") else "-", status, code)

    def _discard_body(self) -> None:
        """Read and drop a small unread body before an early refusal, so the client gets the status
        instead of a TCP reset.  Nothing is parsed or kept."""
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            return
        if 0 < length <= BODY_MAX:
            try:
                self.rfile.read(length)
            except OSError:
                pass

    def do_GET(self) -> None:  # noqa: N802
        if self.path == "/healthz":
            self._reply(200, "ok")
        else:
            self._reply(404, "not-found")

    def do_POST(self) -> None:  # noqa: N802
        relay = self.server.relay
        if relay.locked():
            self._discard_body()
            self._reply(429, "locked")
            return
        if not relay.token_ok(self.headers.get("Authorization", "")):
            self._discard_body()
            self._reply(401, "unauthorized")
            return
        if self.path != PATH:
            self._discard_body()
            self._reply(404, "not-found")
            return
        if (self.headers.get("Content-Type", "").split(";")[0].strip().lower()) != "application/json":
            self._discard_body()
            self._reply(415, "not-json")
            return
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            self._reply(411, "no-length")
            return
        if length <= 0 or length > BODY_MAX:
            if 0 < length <= 4 * BODY_MAX:
                try:
                    self.rfile.read(length)  # drop it unread, so the client sees 413 and not a reset
                except OSError:
                    pass
            self._reply(413, "too-large")
            return
        raw = self.rfile.read(length)
        status, code, ref = relay.handle(raw, self.headers.get("Idempotency-Key", ""))
        self._reply(status, code, ref)

    def _refuse(self) -> None:
        self._reply(405, "method")

    do_PUT = do_DELETE = do_PATCH = do_HEAD = do_OPTIONS = _refuse  # noqa: N815


class Server(socketserver.ThreadingMixIn, socketserver.TCPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, relay: Relay, bind: str, port: int, tls: ssl.SSLContext, allow: frozenset):
        self.relay = relay
        self.tls = tls
        self.allow = allow
        self.slots = threading.BoundedSemaphore(MAX_CONN)
        super().__init__((bind, port), Handler)

    def verify_request(self, request, client_address) -> bool:
        if client_address[0] not in self.allow:
            log.warning("deny src=%s code=not-allowlisted", client_address[0])
            return False
        if not self.slots.acquire(blocking=False):
            log.warning("deny code=busy")
            return False
        return True

    def process_request_thread(self, request, client_address) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()

    def finish_request(self, request, client_address) -> None:
        request.settimeout(HANDSHAKE_S)
        try:
            conn = self.tls.wrap_socket(request, server_side=True)
        except (ssl.SSLError, OSError):
            log.info("code=tls-handshake-failed")
            return
        conn.settimeout(REQUEST_S)
        try:
            self.RequestHandlerClass(conn, client_address, self)
        finally:
            try:
                conn.close()
            except OSError:
                pass


def tls_context(cert: str, key: str) -> ssl.SSLContext:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(cert, key)
    return ctx


def setup_logging(path: str) -> None:
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    if path:
        handler = logging.handlers.RotatingFileHandler(path, maxBytes=1_000_000, backupCount=3)
        os.chmod(path, 0o600)
    else:
        handler = logging.StreamHandler()
    handler.setFormatter(fmt)
    log.addHandler(handler)
    log.setLevel(logging.INFO)


def main(argv=None) -> int:
    os.umask(0o077)
    argv = list(sys.argv[1:] if argv is None else argv)
    path = argv[0] if argv else os.path.expanduser("~/.config/callcatch-relay/config.json")
    try:
        with open(path, encoding="utf-8") as fh:
            cfg = Config(json.load(fh))
    except (OSError, ValueError, KeyError, TypeError) as exc:
        logging.basicConfig()
        log.error("config refused: %s", type(exc).__name__ if not isinstance(exc, ValueError) else exc)
        return 2
    setup_logging(cfg.log_file)
    relay = Relay(cfg.token, cfg.state_file, lambda s, t, h: send_via_bridge(cfg, s, t, h))
    server = Server(relay, cfg.bind, cfg.port, tls_context(cfg.cert, cfg.key), cfg.allow)
    log.info("callcatch-gdit-relay %s listening port=%s", VERSION, cfg.port)
    try:
        server.serve_forever()
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
