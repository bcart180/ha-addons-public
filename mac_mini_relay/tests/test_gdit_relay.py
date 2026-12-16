"""Offline tests for the Mac mini GDIT relay (loopback sockets and throwaway certificates only).

Fake data only: 555-01xx numbers and invented names.
"""
from __future__ import annotations

import hashlib
import http.client
import json
import pathlib
import re
import socket
import ssl
import subprocess
import sys
import threading

import pytest

HERE = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE))
import callcatch_gdit_relay as relay  # noqa: E402

ADDON = HERE.parent / "voicemail" / "rootfs" / "app"
TEST_FROM = "sender@protonmail.com"
TOKEN = "t" * 20 + "0123456789abcdefXYZ-"
REF = "CC-G0T01"
NUM = "(555) 555-0142"
WHEN = "Tue Nov 24, 17:15 ET"


def notice(label="Jordan Hale", num=NUM, left="Yes", prefix=""):
    text = (f"{prefix}Call from {label}\n\nCallback: {num}\n\nTime: {WHEN}\n\n"
            f"Voicemail left: {left}\n\n{relay.GDIT_NOTE}")
    return {"ref": REF, "to": [relay.PINNED_TO], "subject": f"{prefix}Call from {label} at 17:15 ET",
            "text": text, "html": relay.gdit_html(label, num, WHEN, left, prefix)}


def raw(body):
    return json.dumps(body).encode()


class Sends:
    def __init__(self, result=(True, "sent")):
        self.calls = []
        self.result = result

    def __call__(self, subject, text, body_html):
        self.calls.append(subject)
        return self.result


def make(tmp_path, result=(True, "sent"), clock=None):
    sends = Sends(result)
    kwargs = {"clock": clock} if clock else {}
    return relay.Relay(TOKEN.encode(), str(tmp_path / "state.json"), sends, **kwargs), sends


KEY = f"callcatch-gdit-{REF}"


# ------------------------------------------------------------------ shape --
def test_good_notice_sends_once_and_replay_is_deduplicated(tmp_path):
    r, sends = make(tmp_path)
    assert r.handle(raw(notice()), KEY) == (200, "sent", REF)
    assert r.handle(raw(notice()), KEY) == (200, "duplicate", REF)
    assert len(sends.calls) == 1
    state = (tmp_path / "state.json").read_text()
    assert "Jordan" not in state and "555" not in state and REF not in state  # key hash and body hash only
    assert oct((tmp_path / "state.json").stat().st_mode & 0o777) == "0o600"


@pytest.mark.parametrize("label,num", [("unknown caller", NUM), ("Family member", "not provided"),
                                       ("Jordan Hale", "not provided"), ("Mary-Jo O'Neil", NUM), ("Dr. Ames", NUM)])
def test_allowed_labels(tmp_path, label, num):
    r, _ = make(tmp_path)
    assert r.handle(raw(notice(label, num)), KEY)[:2] == (200, "sent")


def test_family_member_with_a_number_is_refused(tmp_path):
    r, sends = make(tmp_path)
    assert r.handle(raw(notice("Family member", NUM)), KEY)[:2] == (422, "family-number")
    assert sends.calls == []


@pytest.mark.parametrize("mutate,code", [
    (lambda b: b.update(text=b["text"].replace(relay.GDIT_NOTE, "Summary: Wants a quote.")), "bad-text"),
    (lambda b: b.update(text=b["text"] + "\n\nCaller: hi this is the transcript"), "bad-text"),
    (lambda b: b.update(text=b["text"].replace("Missed call.", "Missed call and voicemail.")), "bad-text"),
    (lambda b: b.update(html=b["html"].replace("</div>", "<p>Summary: Wants a quote.</p></div>")), "bad-html"),
    (lambda b: b.update(html=b["html"] + '<a href="https://x.example">x</a>'), "bad-html"),
    (lambda b: b.update(subject="Call from Jordan Hale at 17:15 ET\r\nBcc: x"), "bad-subject"),
    (lambda b: b.update(subject="Call from Someone Else at 17:15 ET"), "bad-subject"),
    (lambda b: b.update(text=b["text"].replace(NUM, "(155) 555-0142"), html=b["html"].replace(NUM, "(155) 555-0142")),
     "bad-number"),
])
def test_anything_but_the_exact_shape_is_refused(tmp_path, mutate, code):
    r, sends = make(tmp_path)
    body = notice()
    mutate(body)
    assert r.handle(raw(body), KEY)[:2] == (422, code)
    assert sends.calls == []


@pytest.mark.parametrize("label", ["Please call me back about it", "Jordan 2", "Call me now!", "a" * 41,
                                   "Jordan Hale Smith Jones Brown", "Jordan@Hale", "Jordan  Hale"])
def test_a_sentence_or_odd_text_as_the_label_is_refused(tmp_path, label):
    r, sends = make(tmp_path)
    assert r.handle(raw(notice(label)), KEY)[0] in (422,)
    assert sends.calls == []


@pytest.mark.parametrize("body,code,status", [
    (b"not json", "bad-json", 400),
    (raw({"ref": REF}), "bad-keys", 400),
    (raw({**notice(), "extra": 1}), "bad-keys", 400),
    (raw({**notice(), "ref": "CC-bad"}), "bad-ref", 400),
    (raw({**notice(), "to": ["someone@example.com"]}), "wrong-recipient", 403),
    (raw({**notice(), "to": [relay.PINNED_TO, "x@example.com"]}), "wrong-recipient", 403),
])
def test_request_validation(tmp_path, body, code, status):
    r, sends = make(tmp_path)
    assert r.handle(body, KEY)[:2] == (status, code)
    assert sends.calls == []


def test_idempotency_key_must_match_the_ref(tmp_path):
    r, sends = make(tmp_path)
    assert r.handle(raw(notice()), "")[:2] == (400, "bad-idempotency-key")
    assert r.handle(raw(notice()), "callcatch-gdit-CC-OTHER")[:2] == (400, "bad-idempotency-key")
    assert sends.calls == []


def test_failed_send_is_retryable_and_not_remembered(tmp_path):
    r, sends = make(tmp_path, result=(False, "bridge-pin"))
    assert r.handle(raw(notice()), KEY) == (502, "bridge-pin", REF)
    sends.result = (True, "sent")
    assert r.handle(raw(notice()), KEY) == (200, "sent", REF)


def test_keys_are_kept_at_least_24_hours_then_pruned(tmp_path):
    now = [1_000_000.0]
    r, sends = make(tmp_path, clock=lambda: now[0])
    assert r.handle(raw(notice()), KEY)[1] == "sent"
    now[0] += 24 * 3600 + 60
    assert r.handle(raw(notice()), KEY)[1] == "duplicate"
    now[0] += 25 * 3600
    assert r.handle(raw(notice()), KEY)[1] == "sent"
    assert len(sends.calls) == 2


def test_crash_mid_send_is_in_flight_then_sent_again(tmp_path):
    now = [1_000_000.0]
    r, sends = make(tmp_path, clock=lambda: now[0])
    data = {"keys": {hashlib.sha256(KEY.encode()).hexdigest(): {"status": "sending", "at": now[0]}}, "sends": []}
    (tmp_path / "state.json").write_text(json.dumps(data))
    assert r.handle(raw(notice()), KEY)[:2] == (409, "in-flight")
    now[0] += relay.INFLIGHT_S + 1
    assert r.handle(raw(notice()), KEY)[:2] == (200, "sent")


def test_hourly_and_daily_caps(tmp_path):
    now = [1_000_000.0]
    r, sends = make(tmp_path, clock=lambda: now[0])
    for i in range(relay.SEND_PER_HOUR):
        ref = "CC-" + f"{i:05d}"
        assert r.handle(raw({**notice(), "ref": ref}), f"callcatch-gdit-{ref}")[1] == "sent"
    assert r.handle(raw({**notice(), "ref": "CC-ZZZZZ"}), "callcatch-gdit-CC-ZZZZZ")[:2] == (429, "rate-limited")
    for hour in range(1, 4):
        now[0] += 3601
        for i in range(relay.SEND_PER_HOUR):
            ref = "CC-" + f"{hour}{i:04d}"
            r.handle(raw({**notice(), "ref": ref}), f"callcatch-gdit-{ref}")
            if len(sends.calls) >= relay.SEND_PER_DAY:
                break
    assert len(sends.calls) == relay.SEND_PER_DAY
    assert r.handle(raw({**notice(), "ref": "CC-YYYYY"}), "callcatch-gdit-CC-YYYYY")[:2] == (429, "rate-limited")


def test_token_is_constant_time_and_locks_out_after_repeated_failures(tmp_path):
    now = [1_000_000.0]
    r, _ = make(tmp_path, clock=lambda: now[0])
    assert r.token_ok("Bearer " + TOKEN) is True
    for bad in ("", "Bearer", "Bearer x", "Basic " + TOKEN, "Bearer " + TOKEN + "x"):
        assert r.token_ok(bad) is False
    assert r.locked() is True
    now[0] += relay.LOCKOUT_S + 1
    assert r.locked() is False


# ------------------------------------------------------------------ the add-on agrees --
def test_relay_accepts_exactly_what_the_addon_builds():
    sys.path.insert(0, str(ADDON))
    import gdit_copy
    import gdit_redact
    import notify_render
    import notify_send

    assert relay.GDIT_NOTE == notify_render.GDIT_NOTE
    assert relay.PINNED_TO == gdit_copy.GDIT_RECIPIENT
    for args in (("Jordan Hale", NUM, WHEN, "Yes", ""), ("Family member", "not provided", WHEN, "No", "TEST: "),
                 ("unknown caller", NUM, WHEN, "No", "")):
        assert relay.gdit_html(*args) == notify_render.gdit_html(*args)
    gdit_redact.set_private_words("Zed, Rowan")
    try:
        row = {"ref": REF, "created_at": 1_795_558_500, "has_audio": True,
               "fields": {"caller_name": "Jordan Hale", "caller_name_source": "contact",
                          "caller_id": "+15555550142", "callback_number": "+15555550142"}}
        for r in (row, {**row, "fields": {**row["fields"], "caller_name": "Rowan Howe"}},
                  {**row, "fields": {**row["fields"], "caller_name_source": "spoken"}}):
            mail = notify_render.gdit_email(r)
            body = notify_send.build_gdit_body(mail, relay.PINNED_TO)
            assert body is not None
            assert body["to"] == [relay.PINNED_TO]
            assert relay.notice_shape_ok(body["subject"], body["text"], body["html"]) == ""
    finally:
        gdit_redact.set_private_words("")


# ------------------------------------------------------------------ real sockets --
def _cert(tmp_path, name):
    key, crt = tmp_path / f"{name}.key", tmp_path / f"{name}.crt"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-subj", f"/CN={name}",
                    "-keyout", str(key), "-out", str(crt)], check=True, capture_output=True)
    der = ssl.PEM_cert_to_DER_cert(crt.read_text())
    return str(crt), str(key), hashlib.sha256(der).hexdigest()


class FakeBridge(threading.Thread):
    """A throwaway STARTTLS SMTP server on loopback that records every command it receives."""

    def __init__(self, crt, key):
        super().__init__(daemon=True)
        self.ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.ctx.load_cert_chain(crt, key)
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(2)
        self.port = self.sock.getsockname()[1]
        self.commands = []
        self.data = b""

    def run(self):
        try:
            conn, _ = self.sock.accept()
        except OSError:
            return
        f = conn.makefile("rb")
        conn.sendall(b"220 fake\r\n")
        try:
            while True:
                line = f.readline()
                if not line:
                    return
                cmd = line.decode().strip()
                self.commands.append(cmd.split(" ")[0].upper())
                up = cmd.upper()
                if up.startswith("EHLO"):
                    conn.sendall(b"250-fake\r\n250-STARTTLS\r\n250 AUTH PLAIN LOGIN\r\n")
                elif up.startswith("STARTTLS"):
                    conn.sendall(b"220 go\r\n")
                    conn = self.ctx.wrap_socket(conn, server_side=True)
                    f = conn.makefile("rb")
                elif up.startswith("AUTH"):
                    conn.sendall(b"235 ok\r\n")
                elif up.startswith(("MAIL", "RCPT", "RSET", "NOOP")):
                    self.commands[-1] = cmd
                    conn.sendall(b"250 ok\r\n")
                elif up == "DATA":
                    conn.sendall(b"354 go\r\n")
                    while True:
                        chunk = f.readline()
                        if chunk in (b".\r\n", b""):
                            break
                        self.data += chunk
                    conn.sendall(b"250 queued\r\n")
                elif up == "QUIT":
                    conn.sendall(b"221 bye\r\n")
                    return
                else:
                    conn.sendall(b"502 no\r\n")
        except (OSError, ssl.SSLError):
            return


class BridgeCfg:
    def __init__(self, port, pin):
        self.bridge_port = port
        self.bridge_pin = pin

    from_addr = TEST_FROM

    def bridge_credentials(self):
        return "bridge-user", "bridge-pass-not-real"


def test_bridge_pin_mismatch_sends_no_auth_and_no_message(tmp_path):
    crt, key, _pin = _cert(tmp_path, "bridge")
    fake = FakeBridge(crt, key)
    fake.start()
    ok, code = relay.send_via_bridge(BridgeCfg(fake.port, "0" * 64), "s", "t", "h")
    fake.join(5)
    assert (ok, code) == (False, "bridge-pin")
    assert "AUTH" not in fake.commands and not any(c.startswith(("MAIL", "RCPT")) for c in fake.commands)
    assert "DATA" not in fake.commands and fake.data == b""


def test_bridge_pin_match_sends_from_bryson_to_the_pinned_address_only(tmp_path):
    crt, key, pin = _cert(tmp_path, "bridge")
    fake = FakeBridge(crt, key)
    fake.start()
    body = notice()
    ok, code = relay.send_via_bridge(BridgeCfg(fake.port, pin), body["subject"], body["text"], body["html"])
    fake.join(5)
    assert (ok, code) == (True, "sent")
    assert fake.commands.index("STARTTLS") < fake.commands.index("AUTH")
    lowered = [c.lower() for c in fake.commands]
    assert f"mail from:<{TEST_FROM}>" in lowered
    assert [c for c in lowered if c.startswith("rcpt")] == [f"rcpt to:<{relay.PINNED_TO}>"]
    msg = fake.data.decode()
    assert f"From: Bryson Carter <{TEST_FROM}>" in msg
    assert f"To: {relay.PINNED_TO}" in msg


def _serve(tmp_path, allow=frozenset({"127.0.0.1"}), sends=None):
    crt, key, pin = _cert(tmp_path, "relay")
    sends = sends or Sends()
    rel = relay.Relay(TOKEN.encode(), str(tmp_path / "state.json"), sends)
    server = relay.Server(rel, "127.0.0.1", 0, relay.tls_context(crt, key), allow)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, sends, pin


def _post(port, body, token=TOKEN, path=relay.PATH, key=KEY, pin=None):
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    conn = http.client.HTTPSConnection("127.0.0.1", port, context=ctx, timeout=5)
    headers = {"Content-Type": "application/json", "Idempotency-Key": key}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    conn.request("POST", path, body=body, headers=headers)
    if pin:
        der = conn.sock.getpeercert(binary_form=True)
        assert hashlib.sha256(der).hexdigest() == pin
    resp = conn.getresponse()
    out = resp.status, json.loads(resp.read() or b"{}").get("status")
    conn.close()
    return out


def test_https_end_to_end_token_before_anything(tmp_path):
    server, sends, pin = _serve(tmp_path)
    port = server.server_address[1]
    try:
        assert _post(port, raw(notice()), pin=pin) == (200, "sent")
        assert _post(port, raw(notice())) == (200, "duplicate")
        assert _post(port, raw(notice()), token="w" * 40) == (401, "unauthorized")
        assert _post(port, raw(notice()), token=None) == (401, "unauthorized")
        assert _post(port, b"x" * 40, token="w" * 40, path="/elsewhere") == (401, "unauthorized")  # path not even read
        assert _post(port, raw(notice()), path="/v1/other") == (404, "not-found")
        assert _post(port, b"y" * (relay.BODY_MAX + 1)) == (413, "too-large")
        assert len(sends.calls) == 1
    finally:
        server.shutdown()
        server.server_close()


def test_https_source_not_on_the_allowlist_gets_no_tls(tmp_path):
    server, sends, _pin = _serve(tmp_path, allow=frozenset({"10.9.9.9"}))
    port = server.server_address[1]
    try:
        with pytest.raises((ssl.SSLError, ConnectionError, OSError)):
            _post(port, raw(notice()))
        assert sends.calls == []
    finally:
        server.shutdown()
        server.server_close()


def test_config_guards(tmp_path):
    for bad in ("0.0.0.0", "127.0.0.1", "8.8.8.8", "169.254.1.1", "::1"):
        with pytest.raises(ValueError):
            relay.check_bind(bad)
    assert relay.check_bind("10.0.1.72") == "10.0.1.72"
    for bad in ([], ["8.8.8.8"], ["127.0.0.1"], ["0.0.0.0"]):
        with pytest.raises(ValueError):
            relay.parse_allow(bad)
    assert relay.parse_allow(["10.0.1.25"]) == frozenset({"10.0.1.25"})
    loose = tmp_path / "token"
    loose.write_text(TOKEN)
    loose.chmod(0o644)
    crt, key, _ = _cert(tmp_path, "c")
    pathlib.Path(key).chmod(0o600)
    env = tmp_path / "env"
    env.write_text("PROTON_BRIDGE_USER=u\nPROTON_BRIDGE_PASS=p\n")
    env.chmod(0o600)
    cfg = {"bind": "10.0.1.72", "port": 8443, "allow": ["10.0.1.25"], "cert": crt, "key": key,
           "token_file": str(loose), "bridge_pin": "ab" * 32, "from_addr": TEST_FROM, "bridge_env": str(env),
           "state_file": str(tmp_path / "s.json")}
    with pytest.raises(ValueError):
        relay.Config(cfg)  # world-readable token file
    loose.chmod(0o600)
    c = relay.Config(cfg)
    assert c.bridge_credentials() == ("u", "p")
    assert relay.main([str(tmp_path / "missing.json")]) == 2


def test_logs_carry_no_pii(tmp_path, caplog):
    import logging

    caplog.set_level(logging.INFO, logger="callcatch-gdit-relay")
    server, _sends, _pin = _serve(tmp_path)
    port = server.server_address[1]
    try:
        _post(port, raw(notice()))
        _post(port, raw(notice("Family member", NUM)))
        _post(port, raw(notice()), token="w" * 40)
    finally:
        server.shutdown()
        server.server_close()
    text = caplog.text
    for banned in ("Jordan", "555", "Missed call", TOKEN, relay.PINNED_TO, "Family", "Callback"):
        assert banned not in text, banned
    assert f"ref={REF} status=200 code=sent" in text
    assert "status=401 code=unauthorized" in text
    assert f"ref={REF} status=422 code=family-number" in text


# ------------------------------------------------------------------ SA PR #96 gate: F-1, L-2
@pytest.mark.parametrize("good", ["sender@protonmail.com", "Sender.Two@proton.me"])
def test_f1_from_addr_accepts_proton_addresses(good):
    assert relay.parse_from({"from_addr": good}) == good.lower()


@pytest.mark.parametrize("bad", ["", None, "sender@example.com", "sender@protonmail.com.evil.test", "a b@proton.me",
                                 "sender@protonmail", "@proton.me"])
def test_f1_from_addr_refuses_anything_else(bad):
    with pytest.raises(ValueError):
        relay.parse_from({"from_addr": bad})


def test_f1_source_readme_and_tests_carry_no_personal_address():
    """Every Proton address in the relay sources is a placeholder (sender...) or a regex fragment (b@...)."""
    assert not hasattr(relay, "FROM_ADDR")
    here = pathlib.Path(__file__).resolve()
    for path in (HERE / "callcatch_gdit_relay.py", HERE / "README.md", here, HERE / "config.example.json"):
        for m in re.finditer(r"[A-Za-z0-9._+\-]+@(?:proton\.me|protonmail\.com)", path.read_text()):
            local = m.group(0).split("@")[0].lower()
            assert local.startswith("sender") or len(local) <= 1, path.name


def test_l2_in_flight_sends_count_toward_the_caps():
    now = 1_000_000.0
    keys = {f"k{i}": {"status": "sending", "at": now - 1} for i in range(relay.SEND_PER_HOUR)}
    assert relay.over_cap({"keys": keys, "sends": []}, now, relay.SEND_PER_HOUR, relay.SEND_PER_DAY, relay.INFLIGHT_S)
    keys_stale = {f"k{i}": {"status": "sending", "at": now - relay.INFLIGHT_S - 1} for i in range(relay.SEND_PER_HOUR)}
    assert not relay.over_cap({"keys": keys_stale, "sends": []}, now, relay.SEND_PER_HOUR, relay.SEND_PER_DAY,
                              relay.INFLIGHT_S)
    sends = [now - 7200] * (relay.SEND_PER_DAY - 1)
    assert not relay.over_cap({"keys": {}, "sends": sends}, now, relay.SEND_PER_HOUR, relay.SEND_PER_DAY,
                              relay.INFLIGHT_S)
    assert relay.over_cap({"keys": {"a": {"status": "sending", "at": now}}, "sends": sends}, now, relay.SEND_PER_HOUR,
                          relay.SEND_PER_DAY, relay.INFLIGHT_S)


def test_l2_parallel_requests_cannot_overshoot_the_hourly_cap(tmp_path):
    import time as _t

    started = threading.Event()
    release = threading.Event()
    calls = []

    def slow(subject, text, body_html):
        calls.append(subject)
        started.set()
        release.wait(5)
        return True, "sent"

    r = relay.Relay(TOKEN.encode(), str(tmp_path / "state.json"), slow)
    now = _t.time()
    data = {"keys": {}, "sends": [now - 60] * (relay.SEND_PER_HOUR - 1)}
    (tmp_path / "state.json").write_text(json.dumps(data))
    results = {}

    def first():
        results["a"] = r.handle(raw({**notice(), "ref": "CC-AAAAA"}), "callcatch-gdit-CC-AAAAA")

    th = threading.Thread(target=first)
    th.start()
    assert started.wait(5)
    results["b"] = r.handle(raw({**notice(), "ref": "CC-BBBBB"}), "callcatch-gdit-CC-BBBBB")
    release.set()
    th.join(5)
    assert results["a"][:2] == (200, "sent")
    assert results["b"][:2] == (429, "rate-limited")
    assert len(calls) == 1


def test_ri1_unexpected_sender_exception_releases_the_in_flight_slot(tmp_path):
    calls = []

    def boom(subject, text, body_html):
        calls.append(subject)
        if len(calls) == 1:
            raise RuntimeError("unexpected")
        return True, "sent"

    r = relay.Relay(TOKEN.encode(), str(tmp_path / "state.json"), boom)
    status, code, _ = r.handle(raw(notice()), KEY)
    assert status == 502 and code == "send-error-RuntimeError"
    state = json.loads((tmp_path / "state.json").read_text())
    assert all(v.get("status") != "sending" for v in state["keys"].values())
    # The same notice can be retried at once instead of waiting out INFLIGHT_S.
    assert r.handle(raw(notice()), KEY)[:2] == (200, "sent")
    assert len(calls) == 2
