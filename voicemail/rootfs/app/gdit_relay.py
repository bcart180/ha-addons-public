"""GDIT work notice transport (0.9.6): the Mac mini Proton relay.  Rule 7.

The GDIT notice leaves ONLY through Proton Bridge on the Mac mini.  CallCatch never
sends it through AgentMail, SMTP from the add-on, or any other route; there is no
fallback.  This module is the whole interface to the relay and is deliberately small
so it can be tested without a network.

Contract (the relay side is built separately, with the Q1 Mac mini work):

    POST {gdit_relay_url}/v1/gdit-notice
    Authorization: Bearer <gdit_relay_token>
    Idempotency-Key: callcatch-gdit-<ref>
    Content-Type: application/json
    {"ref": "CC-XXXXX", "to": ["<pinned GDIT address>"], "subject": ..., "text": ..., "html": ...}

    2xx  delivered (a repeat of the same Idempotency-Key is also 2xx and sends nothing)
    408 / 409 / 425 / 429 / 5xx / no answer   retryable (until the 15-minute stale rule drops the job)
    anything else (401, 403, 4xx)             not retryable, the job is parked

The relay must check the bearer token, refuse any recipient that is not its own pinned
GDIT address, and send from the Proton Bridge account.  CallCatch pins the same address
in code and refuses a body that names any other.

Transport rules (fail closed):
* https only, to a private LAN IPv4 literal (RFC 1918; never loopback, 0.0.0.0/8, link-local,
  multicast or reserved) or a *.home.arpa / *.local name.  Never a public host.
* The relay certificate is verified by an exact SHA-256 pin of its DER certificate.
* The token, URL, body and response text are never logged or returned; senders return a
  short code only.
* Not configured (no URL, token or pin): the sender answers "relay-not-configured" as a
  RETRYABLE failure, so the job waits in the queue and is dropped by the 15-minute stale
  rule.  It is never sent another way.
"""
from __future__ import annotations

import ipaddress
import re
from typing import Any, Awaitable, Callable
from urllib.parse import urlsplit

import aiohttp

import gdit_copy
import notify_send
import smtp_send

PATH = "/v1/gdit-notice"
TOKEN_RE = re.compile(r"^[A-Za-z0-9._~\-]{32,128}$")
TIMEOUT = aiohttp.ClientTimeout(total=20)
NOT_CONFIGURED = "relay-not-configured"


def relay_host_allowed(host: str, base_allowed=smtp_send.host_allowed) -> bool:
    """0.9.7 (SA L-1): the relay is a different machine on the LAN.  Refuse loopback (the add-on's own
    container), 0.0.0.0/8, link-local, multicast and reserved ranges on top of the SMTP host rules.
    A *.home.arpa / *.local name passes here; the certificate pin is the trust anchor for names."""
    if not base_allowed(host):
        return False
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return True
    return (ip.is_private and not ip.is_loopback and not ip.is_unspecified and not ip.is_link_local
            and not ip.is_reserved and not ip.is_multicast and ip not in ipaddress.ip_network("0.0.0.0/8"))


def parse_url(raw: Any) -> tuple[str, int] | None:
    """(host, port) for a usable https relay base URL, else None.  No userinfo, path, query or fragment."""
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        parts = urlsplit(text)
        port = parts.port or 443
    except ValueError:
        return None
    if parts.scheme != "https" or parts.username or parts.password or parts.query or parts.fragment:
        return None
    if parts.path not in ("", "/"):
        return None
    host = (parts.hostname or "").lower()
    if not relay_host_allowed(host) or not 1 <= port <= 65535:
        return None
    return host, port


class Config:
    def __init__(self, url: str = "", token: str = "", pin: str = ""):
        self.target = parse_url(url)
        self.token = str(token or "") if TOKEN_RE.fullmatch(str(token or "")) else ""
        self.pin = smtp_send.parse_pin(pin)

    def problem(self) -> str:
        """"" when usable; else a short code.  Never includes a value."""
        if self.target is None:
            return "relay-url"
        if not self.token:
            return "relay-token"
        if not self.pin:
            return "relay-pin"
        return ""

    def url(self) -> str:
        host, port = self.target or ("", 0)
        return f"https://{host}:{port}{PATH}"

    def __repr__(self) -> str:  # never show the host or token
        return f"gdit_relay.Config(ready={not self.problem()})"


def relay_sender(get_session: Callable[[], Any], cfg: Config,
                 presence_check: Callable[[], Awaitable[tuple[str | None, object | None]]] | None,
                 recipient: str = gdit_copy.GDIT_RECIPIENT,
                 *,
                 ignore_work_zone: bool = False,
                 ) -> Callable[[dict], Awaitable[tuple[bool, str, bool]]]:
    """Outbox sender for kind "gdit".  Order of checks, all fail closed:

    stale (15 min) -> at work (re-read now) -> pinned recipient and clean body -> relay configured -> POST.

    0.9.9: ignore_work_zone is a keyword-only switch for the admin test send (POST /api/test_send,
    kind=gdit) only.  When True, the Work-zone read is skipped.  Every other check stays.  The
    real-call outbox sender never passes it, and a job cannot set it.
    """
    skip_zone = ignore_work_zone is True

    async def send(job: dict) -> tuple[bool, str, bool]:
        if gdit_copy.job_is_stale(job):
            return False, "stale", False
        if not skip_zone:
            if presence_check is None:
                return False, "work_unknown", False
            snapshot = await presence_check()
            if not isinstance(snapshot, (tuple, list)) or len(snapshot) != 2:
                return False, "work_unknown", False
            reason = gdit_copy.work_gate(True, snapshot[0], snapshot[1])
            if reason != "ok":
                return False, reason, False
        if notify_send.parse_gdit_recipient(recipient) != gdit_copy.GDIT_RECIPIENT:
            return False, "blocked-address", False
        body = notify_send.build_gdit_body(dict(job.get("payload") or {}), recipient)
        if body is None:
            return False, "blocked-payload", False
        if cfg.problem():
            return False, NOT_CONFIGURED, True  # wait in the queue; the stale rule drops it
        session = get_session()
        if session is None:
            return False, "no-session", True
        body["ref"] = str(job.get("ref") or "")
        headers = {"Authorization": f"Bearer {cfg.token}", "Content-Type": "application/json"}
        idem = notify_send.gdit_idempotency_key(job)
        if idem:
            headers["Idempotency-Key"] = idem
        try:
            async with session.post(cfg.url(), json=body, headers=headers, timeout=TIMEOUT,
                                    allow_redirects=False,
                                    ssl=aiohttp.Fingerprint(bytes.fromhex(cfg.pin))) as resp:
                return notify_send._classify(resp.status)
        except Exception as exc:  # noqa: BLE001
            return False, type(exc).__name__.lower()[:40], True

    return send
