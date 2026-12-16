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
    mod.MAIL_TO = "owner@protonmail.com"
    return mod, pathlib.Path(tmp)


class _Req:
    def __init__(self, body, remote="172.30.32.2", headers=None):
        self.remote = remote
        self.headers = {"X-Remote-User-Id": "admin-1"} if headers is None else headers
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
async def test_gdit_test_notice_has_fixed_shape_and_work_gate_applies(monkeypatch):
    mod, _ = _load_server(monkeypatch)
    mod.GDIT_WORK_COPY = True
    sender = _Sender((False, "not_at_work", False))
    monkeypatch.setattr(mod.gdit_relay, "relay_sender", lambda *a, **k: sender)
    r = await mod.api_test_send(_Req({"kind": "gdit"}))
    assert r.status == 502 and _body(r)["code"] == "not_at_work"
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
