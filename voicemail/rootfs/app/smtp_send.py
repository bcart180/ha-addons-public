"""SMTP sender for the notification outbox (0.8.12): Proton Bridge on the Mac mini.

Deterministic only, like the AgentMail sender.  One recipient (the pinned
Proton mail_to), one From (a Proton address with the display name from
smtp_from_name, default "Bryson Carter").  The rendered subject, text and
HTML go out verbatim as multipart/alternative.

Transport rules (fail closed):
* host must be a private IPv4 literal (RFC 1918 / loopback) or a *.home.arpa /
  *.local name: never a public relay.
* TLS always: STARTTLS (required before AUTH; a server that does not offer it
  is refused) or implicit SSL.
* The Bridge certificate is self-signed (CN=127.0.0.1), so the peer is
  verified by an exact SHA-256 pin of its DER certificate, checked before
  AUTH.  An empty or malformed pin means not configured.
* The password, host, response text and message body are never logged or
  returned.  Senders return a short code only.
"""
from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import re
import smtplib
import socket
import ssl
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid
from typing import Any, Awaitable, Callable

import notify_send

PIN_RE = re.compile(r"^[0-9a-f]{64}$")
HOST_NAME_RE = re.compile(r"^(?=.{1,253}$)([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+(home\.arpa|local)$")
NAME_RE = re.compile(r"^[A-Za-z][A-Za-z .'\-]{0,62}$")
SECURITY = ("starttls", "ssl")
DEFAULT_NAME = "Bryson Carter"
DEFAULT_TIMEOUT = 20


def parse_pin(raw: Any) -> str:
    """sha256 fingerprint as 64 lowercase hex chars (colons and case ignored), else ""."""
    text = re.sub(r"[\s:]", "", str(raw or "")).lower()
    return text if PIN_RE.fullmatch(text) else ""


def host_allowed(raw: Any) -> bool:
    text = str(raw or "").strip().lower()
    if not text:
        return False
    try:
        ip = ipaddress.ip_address(text)
    except ValueError:
        return bool(HOST_NAME_RE.fullmatch(text))
    if ip.version != 4:
        return False
    return ip.is_loopback or (ip.is_private and not ip.is_link_local and not ip.is_unspecified
                              and not ip.is_multicast)


def from_allowed(addr: Any) -> bool:
    """The From must be a Proton address (the Bridge account), never Gmail."""
    return notify_send.recipient_allowed(addr)


def parse_name(raw: Any) -> str:
    text = str(raw or "").strip()
    return text if NAME_RE.fullmatch(text) else DEFAULT_NAME


class Config:
    def __init__(self, host: str, port: int, security: str, username: str, password: str,
                 from_addr: str, from_name: str, pin: str, timeout: int = DEFAULT_TIMEOUT):
        self.host = str(host or "").strip().lower()
        self.port = int(port or 0)
        self.security = security if security in SECURITY else ""
        self.username = str(username or "").strip()
        self.password = str(password or "")
        self.from_addr = str(from_addr or "").strip().lower()
        self.from_name = parse_name(from_name)
        self.pin = parse_pin(pin)
        self.timeout = max(5, min(60, int(timeout or DEFAULT_TIMEOUT)))

    def problem(self) -> str:
        """"" when usable; else a short code.  Never includes a value."""
        if not host_allowed(self.host):
            return "smtp-host"
        if not 1 <= self.port <= 65535:
            return "smtp-port"
        if not self.security:
            return "smtp-security"
        if not self.username or not self.password:
            return "smtp-auth-missing"
        if not from_allowed(self.from_addr):
            return "smtp-from"
        if not self.pin:
            return "smtp-pin"
        return ""

    def __repr__(self) -> str:  # never show the password or host
        return f"smtp.Config(security={self.security}, ready={not self.problem()})"


def build_message(payload: dict, recipient: str, cfg: Config, ref: str = "") -> EmailMessage | None:
    """Same pinned-route checks as the AgentMail body; None when it does not match."""
    body = notify_send.build_agentmail_body(payload, recipient)
    if body is None:
        return None
    msg = EmailMessage()
    msg["From"] = formataddr((cfg.from_name, cfg.from_addr))
    msg["To"] = recipient
    msg["Subject"] = body["subject"]
    msg["Date"] = formatdate(localtime=False)
    domain = cfg.from_addr.rsplit("@", 1)[1]
    clean_ref = ref if notify_send.REF_RE.fullmatch(ref or "") else ""
    msg["Message-ID"] = make_msgid(idstring=f"callcatch-{clean_ref}" if clean_ref else "callcatch", domain=domain)
    msg.set_content(body["text"] or " ")
    msg.add_alternative(body["html"] or "<p></p>", subtype="html")
    return msg


class PinMismatch(Exception):
    pass


class NoStartTLS(Exception):
    pass


def _context() -> ssl.SSLContext:
    # Self-signed Bridge cert: chain/hostname checks are replaced by the exact pin.
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    return ctx


def _check_pin(sock: Any, pin: str) -> None:
    der = sock.getpeercert(binary_form=True) if sock is not None else None
    if not der or hashlib.sha256(der).hexdigest() != pin:
        raise PinMismatch()


def send_blocking(cfg: Config, msg: EmailMessage, recipient: str,
                  smtp_cls: Any = smtplib.SMTP, smtp_ssl_cls: Any = smtplib.SMTP_SSL) -> tuple[bool, str, bool]:
    """One delivery attempt.  Returns (ok, code, retry)."""
    client = None
    try:
        if cfg.security == "ssl":
            client = smtp_ssl_cls(cfg.host, cfg.port, timeout=cfg.timeout, context=_context())
            client.ehlo()
        else:
            client = smtp_cls(cfg.host, cfg.port, timeout=cfg.timeout)
            client.ehlo()
            if not client.has_extn("starttls"):
                raise NoStartTLS()
            client.starttls(context=_context())
            client.ehlo()
        _check_pin(getattr(client, "sock", None), cfg.pin)
        client.login(cfg.username, cfg.password)
        refused = client.send_message(msg, from_addr=cfg.from_addr, to_addrs=[recipient])
        if refused:
            return False, "smtp-rcpt", False
        return True, "sent", False
    except PinMismatch:
        return False, "smtp-pin-mismatch", False
    except NoStartTLS:
        return False, "smtp-no-starttls", False
    except smtplib.SMTPAuthenticationError:
        return False, "smtp-auth", False
    except smtplib.SMTPRecipientsRefused:
        return False, "smtp-rcpt", False
    except smtplib.SMTPSenderRefused as exc:
        return False, f"smtp-{int(exc.smtp_code)}", 400 <= int(exc.smtp_code) < 500
    except smtplib.SMTPDataError as exc:
        return False, f"smtp-{int(exc.smtp_code)}", 400 <= int(exc.smtp_code) < 500
    except smtplib.SMTPResponseException as exc:
        return False, f"smtp-{int(exc.smtp_code)}", 400 <= int(exc.smtp_code) < 500
    except (smtplib.SMTPServerDisconnected, smtplib.SMTPConnectError, socket.timeout, TimeoutError,
            ConnectionError, OSError, ssl.SSLError):
        return False, "smtp-connect", True
    except smtplib.SMTPException:
        return False, "smtp-error", True
    finally:
        if client is not None:
            try:
                client.quit()
            except Exception:  # noqa: BLE001
                try:
                    client.close()
                except Exception:  # noqa: BLE001
                    pass


def smtp_sender(cfg: Config, recipient: str,
                send_fn: Callable[..., tuple[bool, str, bool]] | None = None,
                ) -> Callable[[dict], Awaitable[tuple[bool, str, bool]]]:
    """Outbox sender for kind "email".  Blocking smtplib runs in a worker thread."""
    fn = send_fn or send_blocking

    async def send(job: dict) -> tuple[bool, str, bool]:
        if not notify_send.parse_recipient(recipient):
            return False, "blocked-address", False
        problem = cfg.problem()
        if problem:
            return False, problem, False
        msg = build_message(dict(job.get("payload") or {}), recipient, cfg, str(job.get("ref") or ""))
        if msg is None:
            return False, "blocked-payload", False
        try:
            return await asyncio.get_running_loop().run_in_executor(None, fn, cfg, msg, recipient)
        except Exception as exc:  # noqa: BLE001
            return False, type(exc).__name__.lower()[:40], True

    return send
