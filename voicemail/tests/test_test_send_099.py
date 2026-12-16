"""0.9.9: admin-only POST /api/test_send (Phase B checks).  Fake data only; no network."""
from __future__ import annotations

import importlib.util
import json
import pathlib
import sys
import tempfile
import time

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1] / "rootfs" / "app"
sys.path.insert(0, str(ROOT))
RELAY_SHAPE = ROOT.parents[2] / "mac_mini_relay" / "callcatch_gdit_relay.py"


def _load_server(monkeypatch):
    tmp = tempfile.mkdtemp()
    monkeypatch.setenv("VM_OPTIONS", "/nonexistent/options.json")
    monkeypatch.setenv("VM_MOCK", "1")
    monkeypatch.setenv("VM_DATA_DIR", tmp)
    monkeypatch.setenv("VM_AUDIO_ROOT", str(pathlib.Path(tmp) / "audio"))
    monkeypatch.setenv("VM_LEGACY_PATHS", str(pathlib.Path(tmp) / "missing.json"))
    for name in list(sys.modules):
        if name == "server" or name.startswith("server."):
            del sys.modules[name]
    spec = importlib.util.spec_from_file_location("server", ROOT / "server.py")
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader
    spec.loader.exec_module(mod)
    mod.ALLOW = ["172.30.0.0/16"]
    mod.SUPERVISOR_INGRESS_IP = "172.30.32.2"

    async def gate(_app):
        return "send"

    mod.notify_gate = gate
    mod.MAIL_TO = "owner@protonmail.com"
    return mod, pathlib.Path(tmp)


class _Req:
    def __init__(self, body, remote="172.30.32.2", headers=None):
        self.remote = remote
        self.headers = ({"X-Remote-User-Id": "admin-1", "Sec-Fetch-Site": "same-origin"}
                        if headers is None else headers)
        self.method = "POST"
        self._body = body
        self.app = {}

    async def json(self):
        if isinstance(self._body, Exception):
            raise self._body
        return self._body


def _body(resp):
    return json.loads(resp.body.decode())


class _Sender:
    def __init__(self, result=(True, "sent", False)):
        self.calls = []
        self.result = result

    async def __call__(self, job):
        self.calls.append(job)
        return self.result


@pytest.mark.asyncio
async def test_requires_ingress_admin(monkeypatch):
    mod, _ = _load_server(monkeypatch)
    r = await mod.api_test_send(_Req({"kind": "email"}, remote="172.30.33.9"))
    assert r.status == 403
    r = await mod.api_test_send(_Req({"kind": "email"}, headers={}))
    assert r.status == 403
    r = await mod.api_test_send(_Req({"kind": "email"}, headers={"X-Remote-User-Id": "a", "Sec-Fetch-Site": "cross-site"}))
    assert r.status == 403


@pytest.mark.asyncio
async def test_bad_kind_is_400(monkeypatch):
    mod, _ = _load_server(monkeypatch)
    for body in ({"kind": "push"}, {}, ValueError("x"), ["email"]):
        r = await mod.api_test_send(_Req(body))
        assert r.status == 400


@pytest.mark.asyncio
async def test_email_only_through_smtp_and_rate_limited(monkeypatch):
    mod, tmp = _load_server(monkeypatch)
    sender = _Sender()
    monkeypatch.setattr(mod.smtp_send, "smtp_sender", lambda cfg, to: sender)
    monkeypatch.setattr(mod, "mail_ready", lambda: True)
    mod.MAIL_BACKEND = "agentmail"
    r = await mod.api_test_send(_Req({"kind": "email"}))
    assert r.status == 409 and _body(r)["code"] == "backend-not-smtp" and sender.calls == []
    mod.MAIL_BACKEND = "smtp"
    r = await mod.api_test_send(_Req({"kind": "email"}))
    assert r.status == 200 and _body(r)["code"] == "sent"
    assert len(sender.calls) == 1
    payload = sender.calls[0]["payload"]
    assert payload["subject"] == "CallCatch TEST" and payload["to"] == ["owner@protonmail.com"]
    import notify_send
    assert notify_send.build_agentmail_body(payload, "owner@protonmail.com") is not None
    r = await mod.api_test_send(_Req({"kind": "email"}))
    assert r.status == 429 and _body(r)["code"] == "rate-limited" and len(sender.calls) == 1
    limits = json.loads((tmp / mod.TEST_SEND_FILE).read_text())
    limits["email"] = time.time() - mod.TEST_SEND_INTERVAL_S - 1
    (tmp / mod.TEST_SEND_FILE).write_text(json.dumps(limits))
    r = await mod.api_test_send(_Req({"kind": "email"}))
    assert r.status == 200 and len(sender.calls) == 2


@pytest.mark.asyncio
async def test_gdit_refused_while_work_copy_off(monkeypatch):
    mod, tmp = _load_server(monkeypatch)
    called = []
    monkeypatch.setattr(mod.gdit_relay, "relay_sender", lambda *a, **k: called.append(1))
    mod.GDIT_WORK_COPY = False
    r = await mod.api_test_send(_Req({"kind": "gdit"}))
    assert r.status == 409 and _body(r)["code"] == "gdit-disabled"
    assert called == [] and not (tmp / mod.TEST_SEND_FILE).exists()


@pytest.mark.asyncio
async def test_gdit_test_notice_has_fixed_shape(monkeypatch):
    mod, _ = _load_server(monkeypatch)
    mod.GDIT_WORK_COPY = True
    sender = _Sender()
    seen = {}

    def factory(*a, **k):
        seen.update(k)
        return sender

    monkeypatch.setattr(mod.gdit_relay, "relay_sender", factory)
    r = await mod.api_test_send(_Req({"kind": "gdit"}))
    assert r.status == 200 and _body(r)["code"] == "sent"
    assert seen.get("ignore_work_zone") is True
    job = sender.calls[0]
    p = job["payload"]
    assert p["subject"].startswith("TEST: Call from unknown caller at ")
    assert "Callback: (555) 555-0100" in p["text"]
    assert p["text"].endswith("Missed call. Details are in CallCatch at home.")
    import notify_send
    import gdit_copy
    assert notify_send.build_gdit_body(p, gdit_copy.GDIT_RECIPIENT) is not None
    assert job["created_at"] > 0 and job["ref"].startswith("CC-T") and len(job["ref"]) == 8
    if RELAY_SHAPE.exists():
        spec = importlib.util.spec_from_file_location("relay_shape", RELAY_SHAPE)
        relay = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(relay)
        assert relay.notice_shape_ok(p["subject"], p["text"], p["html"]) == ""
        assert relay.REF_RE.fullmatch(job["ref"])


@pytest.mark.asyncio
async def test_kinds_have_separate_limits_and_logs_are_codes_only(monkeypatch, caplog):
    mod, _ = _load_server(monkeypatch)
    monkeypatch.setattr(mod.smtp_send, "smtp_sender", lambda cfg, to: _Sender())
    monkeypatch.setattr(mod, "mail_ready", lambda: True)
    monkeypatch.setattr(mod.gdit_relay, "relay_sender", lambda *a, **k: _Sender())
    mod.MAIL_BACKEND = "smtp"
    mod.GDIT_WORK_COPY = True
    caplog.set_level("INFO")
    assert (await mod.api_test_send(_Req({"kind": "email"}))).status == 200
    assert (await mod.api_test_send(_Req({"kind": "gdit"}))).status == 200
    assert (await mod.api_test_send(_Req({"kind": "gdit"}))).status == 429
    logs = [x.getMessage() for x in caplog.records if "test_send" in x.getMessage()]
    assert logs and all(m.startswith("test_send kind=") for m in logs)
    assert not any("@" in m or "555" in m for m in logs)


class _Resp:
    def __init__(self, status):
        self.status = status

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _Session:
    def __init__(self, status=200):
        self.status = status
        self.posts = []

    def post(self, url, **kw):
        self.posts.append((url, kw))
        return _Resp(self.status)


def _relay_cfg():
    import gdit_relay
    return gdit_relay.Config("https://10.0.0.5:8443", "t" * 40, "ab" * 32)


async def _home():
    return "home", []


@pytest.mark.asyncio
async def test_real_call_still_not_at_work_while_admin_test_delivers(monkeypatch):
    """Decision 2026-12-15 20:48 ET: only the admin test skips the Work-zone gate."""
    import time

    import gdit_relay
    import notify_render

    mod, _ = _load_server(monkeypatch)
    now = time.time()
    ref, payload = mod.test_gdit_payload(now)
    job = {"ref": ref, "created_at": now, "payload": payload}

    # Real-call sender, built the way build_senders builds it: away from Work -> not_at_work, no POST.
    real_sess = _Session()
    real = gdit_relay.relay_sender(lambda: real_sess, _relay_cfg(), presence_check=_home)
    assert await real(job) == (False, "not_at_work", False)
    assert real_sess.posts == []
    # A job cannot ask to skip the gate.
    assert await real({**job, "ignore_work_zone": True}) == (False, "not_at_work", False)
    assert real_sess.posts == []

    # Admin test path through the endpoint, with Bryson at home: delivered once.
    mod.GDIT_WORK_COPY = True
    test_sess = _Session()
    mod._box(mod.make_app())["session"] = test_sess
    app = mod.make_app()
    mod._box(app)["session"] = test_sess

    async def home_presence(_app):
        return "home", []

    monkeypatch.setattr(mod, "read_work_presence", home_presence)
    monkeypatch.setattr(mod, "GDIT_RELAY", _relay_cfg())
    req = _Req({"kind": "gdit"})
    req.app = app
    r = await mod.api_test_send(req)
    assert r.status == 200 and _body(r)["code"] == "sent"
    assert len(test_sess.posts) == 1
    url, kw = test_sess.posts[0]
    assert url == "https://10.0.0.5:8443/v1/gdit-notice"
    assert kw["json"]["subject"].startswith("TEST: ")
    assert kw["headers"]["Authorization"] == "Bearer " + "t" * 40
    assert notify_render.GDIT_NOTE in kw["json"]["text"]


@pytest.mark.asyncio
async def test_admin_test_keeps_every_other_relay_guard(monkeypatch):
    import time

    import gdit_relay

    mod, _ = _load_server(monkeypatch)
    now = time.time()
    ref, payload = mod.test_gdit_payload(now)
    sess = _Session()
    send = gdit_relay.relay_sender(lambda: sess, _relay_cfg(), presence_check=None, ignore_work_zone=True)
    # stale
    assert await send({"ref": ref, "created_at": now - 3600, "payload": payload}) == (False, "stale", False)
    # shape: a synopsis line is refused
    bad = {**payload, "text": payload["text"] + "\n\nextra"}
    assert await send({"ref": ref, "created_at": now, "payload": bad}) == (False, "blocked-payload", False)
    # recipient pinned
    wrong = {**payload, "to": ["someone@example.com"]}
    assert await send({"ref": ref, "created_at": now, "payload": wrong}) == (False, "blocked-payload", False)
    assert sess.posts == []
    # only the literal True skips the gate
    strict = gdit_relay.relay_sender(lambda: sess, _relay_cfg(), presence_check=_home, ignore_work_zone="yes")
    assert await strict({"ref": ref, "created_at": now, "payload": payload}) == (False, "not_at_work", False)


def test_only_the_test_path_passes_ignore_work_zone():
    import inspect

    import gdit_relay

    src = (ROOT / "server.py").read_text()
    assert src.count("ignore_work_zone") == 1
    start = src.index("async def api_test_send")
    end = src.index("\ndef ", start + 10)
    assert "ignore_work_zone=True" in src[start:end]
    param = inspect.signature(gdit_relay.relay_sender).parameters["ignore_work_zone"]
    assert param.kind is inspect.Parameter.KEYWORD_ONLY and param.default is False


@pytest.mark.asyncio
async def test_l1_test_send_refused_unless_notify_gate_sends(monkeypatch):
    mod, tmp = _load_server(monkeypatch)
    sender = _Sender()
    monkeypatch.setattr(mod.smtp_send, "smtp_sender", lambda cfg, to: sender)
    monkeypatch.setattr(mod, "mail_ready", lambda: True)
    mod.MAIL_BACKEND = "smtp"
    for state in ("dry_run", "hold"):
        async def gate(_app, state=state):
            return state

        monkeypatch.setattr(mod, "notify_gate", gate)
        r = await mod.api_test_send(_Req({"kind": "email"}))
        assert r.status == 409 and _body(r)["code"] == "notify-held"
    assert sender.calls == [] and not (tmp / mod.TEST_SEND_FILE).exists()


@pytest.mark.asyncio
async def test_l2_bad_rate_limit_file_refuses_and_is_not_reset(monkeypatch):
    mod, tmp = _load_server(monkeypatch)
    sender = _Sender()
    monkeypatch.setattr(mod.smtp_send, "smtp_sender", lambda cfg, to: sender)
    monkeypatch.setattr(mod, "mail_ready", lambda: True)
    mod.MAIL_BACKEND = "smtp"
    path = tmp / mod.TEST_SEND_FILE
    for bad in ("{broken", "[]", '{"email": "soon"}', '{"email": true}', '{"email": -5}', '{"push": 1}'):
        path.write_text(bad)
        r = await mod.api_test_send(_Req({"kind": "email"}))
        assert r.status == 409 and _body(r)["code"] == "rate-limit-state-bad", bad
        assert path.read_text() == bad
    assert sender.calls == []
    path.unlink()
    r = await mod.api_test_send(_Req({"kind": "email"}))
    assert r.status == 200 and len(sender.calls) == 1


@pytest.mark.asyncio
async def test_fetch_site_required_for_test_send_and_clear_one(monkeypatch):
    mod, _ = _load_server(monkeypatch)
    missing = {"X-Remote-User-Id": "admin-1"}
    r = await mod.api_test_send(_Req({"kind": "email"}, headers=missing))
    assert r.status == 403 and _body(r)["error"] == "fetch-site-required"
    r = await mod.api_clear_one(_Req({"voicemail_id": "pa-cc-none1"}, headers=missing))
    assert r.status == 403 and _body(r)["error"] == "fetch-site-required"
    for site in ("same-origin", "none"):
        h = {"X-Remote-User-Id": "admin-1", "Sec-Fetch-Site": site}
        assert mod.deny_fetch_site_required(_Req({}, headers=h)) is None
    for site in ("cross-site", "same-site", ""):
        h = {"X-Remote-User-Id": "admin-1", "Sec-Fetch-Site": site}
        assert mod.deny_fetch_site_required(_Req({}, headers=h)).status == 403
