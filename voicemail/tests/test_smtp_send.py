"""0.8.12 SMTP route (Proton Bridge on the Mac mini).  Fake data, local sockets only."""
from __future__ import annotations

import asyncio
import base64
import email
import hashlib
import shutil
import socket
import ssl
import subprocess
import threading

import pytest

from test_trust import _load  # noqa: F401 - puts rootfs/app on sys.path

import smtp_send  # noqa: E402

TO = "callcatch-test@proton.me"
FROM = "sender-test@protonmail.com"
PASS = "bridge-pass-555-" + "y" * 16


def payload(subject="Pat called at 09:37 ET"):
    return {"to": [TO], "category": "callcatch_phone_message", "subject": subject,
            "text": "Caller: please call back", "html": "<p>Caller: please call back</p>"}


def cfg(**kw):
    base = dict(host="127.0.0.1", port=1026, security="starttls", username=FROM, password=PASS,
                from_addr=FROM, from_name="Bryson Carter", pin="a" * 64)
    base.update(kw)
    return smtp_send.Config(**base)


# --- config / allowlists -------------------------------------------------------

@pytest.mark.parametrize("host,ok", [
    ("127.0.0.1", True), ("10.1.2.3", True), ("192.168.1.9", True), ("172.20.0.5", True),
    ("mini.home.arpa", True), ("brysons-mac-mini.local", True),
    ("8.8.8.8", False), ("smtp.gmail.com", False), ("169.254.1.1", False), ("0.0.0.0", False),
    ("::1", False), ("", False), ("mini.home.arpa.evil.com", False), ("100.77.1.2", False),
])
def test_host_allowlist(host, ok):
    assert smtp_send.host_allowed(host) is ok


def test_config_problems_fail_closed_and_repr_hides_secrets():
    assert cfg().problem() == ""
    assert cfg(host="8.8.8.8").problem() == "smtp-host"
    assert cfg(security="none").problem() == "smtp-security"
    assert cfg(password="").problem() == "smtp-auth-missing"
    assert cfg(from_addr="x@gmail.com").problem() == "smtp-from"
    assert cfg(from_addr="x@example.com").problem() == "smtp-from"
    assert cfg(pin="").problem() == "smtp-pin"
    assert cfg(pin="zz").problem() == "smtp-pin"
    colon = ":".join(["AB"] * 32)
    assert cfg(pin=colon).pin == "ab" * 32
    assert PASS not in repr(cfg()) and "127.0.0.1" not in repr(cfg())
    assert cfg(from_name="<script>").from_name == "Bryson Carter"


def test_message_from_display_name_and_pinned_route():
    msg = smtp_send.build_message(payload(), TO, cfg(), "CC-ABCDE")
    assert msg["From"] == "Bryson Carter <sender-test@protonmail.com>"
    assert msg["To"] == TO and msg["Subject"] == "Pat called at 09:37 ET"
    assert "callcatch-CC-ABCDE" in msg["Message-ID"]
    assert msg.is_multipart() and [p.get_content_type() for p in msg.iter_parts()] == ["text/plain", "text/html"]
    assert smtp_send.build_message(payload(), "someone@gmail.com", cfg()) is None
    bad = payload()
    bad["to"] = ["other@proton.me"]
    assert smtp_send.build_message(bad, TO, cfg()) is None
    assert smtp_send.build_message(payload(subject="a\r\nBcc: x@y.z"), TO, cfg()) is None


# --- classification with fake smtplib --------------------------------------------

class FakeSock:
    def __init__(self, der):
        self.der = der

    def getpeercert(self, binary_form=False):
        return self.der


def fake_cls(script):
    class Fake:
        def __init__(self, host, port, timeout=None, context=None):
            script.setdefault("calls", []).append("connect")
            self.sock = FakeSock(script.get("der", b"cert"))
            if script.get("connect_exc"):
                raise script["connect_exc"]

        def ehlo(self):
            script["calls"].append("ehlo")

        def has_extn(self, name):
            return script.get("starttls", True)

        def starttls(self, context=None):
            script["calls"].append("starttls")

        def login(self, u, p):
            script["calls"].append("login")
            if script.get("login_exc"):
                raise script["login_exc"]

        def send_message(self, msg, from_addr=None, to_addrs=None):
            script["calls"].append("send")
            if script.get("send_exc"):
                raise script["send_exc"]
            return script.get("refused", {})

        def quit(self):
            script["calls"].append("quit")

    return Fake


def run(script, **kw):
    c = cfg(pin=hashlib.sha256(b"cert").hexdigest(), **kw)
    msg = smtp_send.build_message(payload(), TO, c)
    return smtp_send.send_blocking(c, msg, TO, smtp_cls=fake_cls(script), smtp_ssl_cls=fake_cls(script))


def test_starttls_then_pin_then_login_order():
    s = {}
    assert run(s) == (True, "sent", False)
    assert s["calls"][:6] == ["connect", "ehlo", "starttls", "ehlo", "login", "send"]


def test_no_starttls_refuses_before_login():
    s = {"starttls": False}
    assert run(s) == (False, "smtp-no-starttls", False)
    assert "login" not in s["calls"]


def test_pin_mismatch_refuses_before_login():
    s = {"der": b"other-cert"}
    assert run(s) == (False, "smtp-pin-mismatch", False)
    assert "login" not in s["calls"]


def test_ssl_mode_checks_pin_too():
    s = {"der": b"other-cert"}
    assert run(s, security="ssl") == (False, "smtp-pin-mismatch", False)
    s = {}
    assert run(s, security="ssl") == (True, "sent", False) and "starttls" not in s["calls"]


@pytest.mark.parametrize("exc,code,retry", [
    (smtp_send.smtplib.SMTPAuthenticationError(535, b"no"), "smtp-auth", False),
    (smtp_send.smtplib.SMTPRecipientsRefused({TO: (550, b"no")}), "smtp-rcpt", False),
    (smtp_send.smtplib.SMTPDataError(451, b"later"), "smtp-451", True),
    (smtp_send.smtplib.SMTPDataError(554, b"no"), "smtp-554", False),
    (smtp_send.smtplib.SMTPSenderRefused(421, b"busy", FROM), "smtp-421", True),
    (smtp_send.smtplib.SMTPServerDisconnected("x"), "smtp-connect", True),
    (socket.timeout("x"), "smtp-connect", True),
])
def test_error_classification(exc, code, retry):
    key = "login_exc" if isinstance(exc, smtp_send.smtplib.SMTPAuthenticationError) else "send_exc"
    assert run({key: exc}) == (False, code, retry)


def test_connect_refused_is_transient():
    assert run({"connect_exc": ConnectionRefusedError()}) == (False, "smtp-connect", True)


def test_refused_recipient_dict_is_permanent():
    assert run({"refused": {TO: (550, b"x")}}) == (False, "smtp-rcpt", False)


def test_sender_wrapper_blocks_bad_config_and_never_returns_secret():
    sent = []

    def fn(c, msg, rcpt):
        sent.append(rcpt)
        return True, "sent", False

    async def go(c, rcpt=TO, job=None):
        return await smtp_send.smtp_sender(c, rcpt, send_fn=fn)(job or {"ref": "CC-ABCDE", "payload": payload()})

    assert asyncio.run(go(cfg(host="8.8.8.8"))) == (False, "smtp-host", False)
    assert asyncio.run(go(cfg(), rcpt="x@gmail.com")) == (False, "blocked-address", False)
    assert asyncio.run(go(cfg(), job={"payload": {"to": ["x"]}})) == (False, "blocked-payload", False)
    assert sent == []
    assert asyncio.run(go(cfg())) == (True, "sent", False) and sent == [TO]


# --- real socket STARTTLS against a local fake Bridge -----------------------------

class MiniBridge(threading.Thread):
    """Just enough ESMTP: EHLO, STARTTLS, AUTH PLAIN, MAIL, RCPT, DATA, QUIT."""

    def __init__(self, certfile, keyfile):
        super().__init__(daemon=True)
        self.srv = socket.socket()
        self.srv.bind(("127.0.0.1", 0))
        self.srv.listen(1)
        self.port = self.srv.getsockname()[1]
        self.ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.ctx.load_cert_chain(certfile, keyfile)
        self.auth = None
        self.data = b""
        self.tls_before_auth = None

    def run(self):
        conn, _ = self.srv.accept()
        f = conn.makefile("rwb")
        tls = False

        def send(line):
            f.write(line.encode() + b"\r\n")
            f.flush()

        send("220 127.0.0.1 ESMTP Service Ready")
        while True:
            line = f.readline().decode().strip()
            if not line:
                break
            cmd = line.upper()
            if cmd.startswith("EHLO"):
                send("250-Hello")
                if not tls:
                    send("250-STARTTLS")
                send("250 AUTH PLAIN")
            elif cmd == "STARTTLS":
                send("220 go")
                conn = self.ctx.wrap_socket(conn, server_side=True)
                f = conn.makefile("rwb")
                tls = True
            elif cmd.startswith("AUTH PLAIN"):
                self.tls_before_auth = tls
                self.auth = base64.b64decode(line.split()[2]).split(b"\0")[1:]
                send("235 ok")
            elif cmd.startswith("MAIL") or cmd.startswith("RCPT"):
                send("250 ok")
            elif cmd == "DATA":
                send("354 go")
                buf = b""
                while True:
                    chunk = f.readline()
                    if chunk == b".\r\n":
                        break
                    buf += chunk
                self.data = buf
                send("250 queued")
            elif cmd == "QUIT":
                send("221 bye")
                break
        conn.close()


@pytest.mark.skipif(not shutil.which("openssl"), reason="openssl not available")
def test_real_starttls_pinned_send(tmp_path):
    key, crt = tmp_path / "k.pem", tmp_path / "c.pem"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", str(key),
                    "-out", str(crt), "-days", "1", "-subj", "/CN=127.0.0.1"], check=True, capture_output=True)
    der = ssl.PEM_cert_to_DER_cert(crt.read_text())
    pin = hashlib.sha256(der).hexdigest()
    srv = MiniBridge(str(crt), str(key))
    srv.start()
    c = cfg(port=srv.port, pin=pin)
    msg = smtp_send.build_message(payload(), TO, c, "CC-ABCDE")
    assert smtp_send.send_blocking(c, msg, TO) == (True, "sent", False)
    srv.join(5)
    assert srv.tls_before_auth is True and srv.auth == [FROM.encode(), PASS.encode()]
    got = email.message_from_bytes(srv.data)
    assert got["From"] == "Bryson Carter <sender-test@protonmail.com>" and got["To"] == TO
    # Wrong pin against the same real server: refused before AUTH.
    srv2 = MiniBridge(str(crt), str(key))
    srv2.start()
    c2 = cfg(port=srv2.port, pin="b" * 64)
    assert smtp_send.send_blocking(c2, msg, TO) == (False, "smtp-pin-mismatch", False)
    srv2.join(5)
    assert srv2.auth is None


# --- server wiring ------------------------------------------------------------------

def test_server_smtp_backend_wiring(monkeypatch, tmp_path):
    mod = _load(monkeypatch, tmp_path, mail_backend="smtp", mail_to=TO, smtp_host="mini.home.arpa",
                smtp_port=1026, smtp_security="starttls", smtp_username=FROM, smtp_password=PASS,
                smtp_from=FROM, smtp_tls_sha256="c" * 64)
    assert mod.MAIL_BACKEND == "smtp" and mod.mail_ready() is True and mod.MAIL_FROM == FROM
    assert mod.SMTP.from_name == "Bryson Carter"
    senders = mod.build_senders(mod.make_app())
    assert "email" in senders and "gdit" not in senders


def test_server_smtp_public_host_turns_email_off(monkeypatch, tmp_path):
    mod = _load(monkeypatch, tmp_path, mail_backend="smtp", mail_to=TO, smtp_host="8.8.8.8",
                smtp_username=FROM, smtp_password=PASS, smtp_from=FROM, smtp_tls_sha256="c" * 64)
    assert mod.mail_ready() is False and "email" not in mod.build_senders(mod.make_app())


def test_smtp_password_is_a_remembered_secret(monkeypatch, tmp_path):
    mod = _load(monkeypatch, tmp_path, mail_backend="smtp", smtp_password=PASS)
    assert PASS in mod._SECRETS


@pytest.mark.asyncio
async def test_dead_email_raises_one_pii_free_notification(monkeypatch, tmp_path):
    mod = _load(monkeypatch, tmp_path)
    calls = []

    async def fake_service(session, domain, service, data=None):
        calls.append((domain, service, dict(data or {})))
        return 200, {}

    monkeypatch.setattr(mod, "ha_call_service", fake_service)
    app = mod.make_app()
    mod._box(app)["session"] = object()
    await mod.email_failed_alert(app, {"ref": "CC-ABCDE", "last_code": "smtp-auth", "kind": "email"})
    assert calls and calls[0][:2] == ("persistent_notification", "create")
    d = calls[0][2]
    assert d["notification_id"] == "callcatch_email_failed_cc_abcde"
    assert "CC-ABCDE" in d["message"] and "smtp-auth" in d["message"] and "@" not in d["message"]



def test_shipped_smtp_defaults_pass_the_supervisor_schema():
    """Regression: 0.8.12 failed to start on HA because the empty smtp_from and
    smtp_tls_sha256 defaults did not match their strict match() schema.  The
    Supervisor merges new option defaults into saved options on update, so every
    shipped smtp_* default must satisfy its own schema entry."""
    import re
    from pathlib import Path

    import yaml

    cfg = yaml.safe_load((Path(__file__).resolve().parent.parent / "config.yaml").read_text())
    checked = 0
    for key, default in cfg["options"].items():
        if not key.startswith("smtp_"):
            continue
        rule = str(cfg["schema"][key])
        m = re.fullmatch(r"match\((.*)\)\??", rule)
        if m:
            assert re.search(m.group(1), str(default)), key
            checked += 1
    assert checked == 3  # smtp_from, smtp_from_name, smtp_tls_sha256
