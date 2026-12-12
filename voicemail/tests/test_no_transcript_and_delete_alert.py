"""0.8.12: no-transcript drop rule and loud failed Telnyx deletes.  Fake data only."""
from __future__ import annotations

import json
import logging

import pytest
from aiohttp.test_utils import TestClient, TestServer

from test_telnyx_capture import (  # also puts rootfs/app on sys.path
    CALLER, REC, FakeNet, _emails, _post, hangup_event, saved_event,
)
from test_telnyx_capture import mod as _mod_fixture_def

import agent_calls  # noqa: E402
import telnyx_capture  # noqa: E402

_mod_fixture = _mod_fixture_def.__wrapped__

@pytest.fixture
def mod(monkeypatch, tmp_path):
    return _mod_fixture(monkeypatch, tmp_path)


GREETING = "Hi, you have reached the assistant on a recorded line"


def greeting_only() -> dict:
    words = [{"text": w, "start": 0.1 * i} for i, w in enumerate(GREETING.split())]
    return {"text": GREETING, "duration": 2, "channels": [
        {"index": 0, "text": GREETING, "words": words},
        {"index": 1, "text": "", "words": []},
    ]}


def caller_spoke() -> dict:
    a = [{"text": w, "start": 0.1 * i} for i, w in enumerate(GREETING.split())]
    c = [{"text": w, "start": 3 + 0.1 * i} for i, w in enumerate("this is Pat please call back".split())]
    return {"text": "", "duration": 6, "channels": [
        {"index": 0, "text": GREETING, "words": a},
        {"index": 1, "text": "this is Pat please call back", "words": c},
    ]}


def _outbox(mod, app) -> dict:
    _calls, outbox = mod.ensure_agent(app)
    if not outbox.path.exists():
        return {}
    return json.loads(outbox.path.read_text(encoding="utf-8"))["jobs"]


async def _run(mod, app, net, gate="send", now=None):
    cap = mod.ensure_capture(app)
    return await cap.advance(net, lambda job: mod.attach_capture(app, job), now=now, delete_gate=gate,
                             drop=lambda job: mod.drop_capture(app, job))


def _audio(cap) -> list:
    return [p for p in cap.dir.iterdir() if p.suffix in (".wav", ".mp3")]


# --- caller_speech -----------------------------------------------------------

def test_caller_speech_rules():
    cs = telnyx_capture.caller_speech
    assert cs({}, "dual", "") is False
    assert cs({}, "dual", "   ") is False
    assert cs({}, "dual", "Assistant: hello\nCaller: hi there") is True
    assert cs({}, "dual", "Assistant: you have reached the line") is False
    assert cs({}, "dual", "Assistant: hi\nCaller:   ") is False
    g = greeting_only()
    assert cs(g, "dual", GREETING) is False
    assert cs(caller_spoke(), "dual", "anything") is True
    # Single channel or ambiguous unlabeled text is kept (never drop a real message).
    assert cs({"text": GREETING}, "single", GREETING) is True
    assert cs({"channels": [{"index": 0, "text": "hello who is this"}, {"index": 1, "text": ""}]},
              "dual", "hello who is this") is True


# --- drop flow -----------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("stt", [greeting_only(), {"text": "", "words": [], "duration": 2}])
async def test_no_speech_is_not_stored_not_notified_and_deleted(mod, stt):
    async with TestClient(TestServer(mod.make_app())) as client:
        app = client.server.app
        await _post(client, hangup_event())
        await _post(client, saved_event())
        net = FakeNet([stt])
        codes = await _run(mod, app, net)
        assert "recording dropped-no-speech" in codes
        assert _outbox(mod, app) == {}  # no email, no push
        assert mod.ensure_agent(app)[0].all() == []  # no call row
        assert mod.ensure_runtime(app).list_items() == []  # nothing in the inbox / HA sensor
        cap = mod.ensure_capture(app)
        job = cap.get(REC)
        assert net.deleted == [REC]
        assert job["state"] == "done" and job["deleted"] == "yes" and job["dropped"] is True
        assert job["transcript"] == "" and job["from"] == "" and job["file"] == "" and job["ref"] == ""
        assert _audio(cap) == []


@pytest.mark.asyncio
async def test_no_speech_in_dry_run_keeps_remote_but_still_silent(mod):
    async with TestClient(TestServer(mod.make_app())) as client:
        app = client.server.app
        await _post(client, saved_event())
        net = FakeNet([greeting_only()])
        await _run(mod, app, net, gate="dry_run")
        assert _outbox(mod, app) == {} and mod.ensure_runtime(app).list_items() == []
        job = mod.ensure_capture(app).get(REC)
        assert net.deleted == [] and job["deleted"] == "dry_run" and job["state"] == "done"


@pytest.mark.asyncio
async def test_no_speech_unknown_gate_holds_the_delete(mod):
    async with TestClient(TestServer(mod.make_app())) as client:
        app = client.server.app
        await _post(client, saved_event())
        net = FakeNet([greeting_only()])
        await _run(mod, app, net, gate="hold")
        job = mod.ensure_capture(app).get(REC)
        assert net.deleted == [] and job["state"] == "delete" and job["last_error"] == "dry-run-unknown"
        assert _outbox(mod, app) == {}


@pytest.mark.asyncio
async def test_caller_speech_still_notifies(mod):
    async with TestClient(TestServer(mod.make_app())) as client:
        app = client.server.app
        await _post(client, hangup_event())
        await _post(client, saved_event())
        net = FakeNet([caller_spoke()])
        await _run(mod, app, net)
        assert len(_emails(mod, app)) == 1
        assert net.deleted == [REC]
        assert len(mod.ensure_runtime(app).list_items()) == 1


@pytest.mark.asyncio
async def test_no_speech_kept_when_agent_row_has_content(mod):
    async with TestClient(TestServer(mod.make_app())) as client:
        app = client.server.app
        calls, _ = mod.ensure_agent(app)
        calls.touch("a" * 32, fields={"reason": "please call about the invoice"}, caller_hint=CALLER)
        await _post(client, saved_event())
        net = FakeNet([greeting_only()])
        await _run(mod, app, net)
        assert len(_emails(mod, app)) == 1  # kept: the agent took a message


def test_drop_capture_removes_caller_id_only_row(tmp_path):
    calls = agent_calls.AgentCalls(tmp_path / "calls.json")
    calls.touch("b" * 32, caller_hint=CALLER)
    assert calls.drop_capture({"recording_id": REC, "session": "", "caller": CALLER}) is True
    assert calls.all() == []
    calls.touch("c" * 32, fields={"reason": "x"}, caller_hint=CALLER)
    assert calls.drop_capture({"recording_id": REC, "session": "", "caller": CALLER}) is False
    assert len(calls.all()) == 1


@pytest.mark.asyncio
async def test_caller_id_only_final_is_not_stored_or_notified(mod):
    async with TestClient(TestServer(mod.make_app())) as client:
        app = client.server.app
        calls, _ = mod.ensure_agent(app)
        res = calls.touch("d" * 32, caller_hint=CALLER)
        row = dict(res["row"])
        await mod.deliver_final(app, row)
        assert _outbox(mod, app) == {} and mod.ensure_runtime(app).list_items() == []
        assert calls.by_ref(row["ref"]).get("dropped_no_transcript") is True


# --- failed delete alert ---------------------------------------------------------

class FailNet(FakeNet):
    def __init__(self, stt, fails: int):
        super().__init__(stt)
        self.fails = fails

    async def delete(self, recording_id: str) -> bool:
        if self.fails > 0:
            self.fails -= 1
            return False
        self.deleted.append(recording_id)
        return True


@pytest.mark.asyncio
async def test_failed_delete_raises_ha_alert_then_clears(mod, monkeypatch, caplog):
    services: list = []
    events: list = []

    async def fake_service(session, domain, service, data=None):
        services.append((domain, service, dict(data or {})))
        return 200, {}

    async def fake_event(session, event_type, data):
        events.append((event_type, dict(data)))
        return 200, {}

    monkeypatch.setattr(mod, "ha_call_service", fake_service)
    monkeypatch.setattr(mod, "ha_fire_event", fake_event)
    caplog.set_level(logging.INFO)
    async with TestClient(TestServer(mod.make_app())) as client:
        app = client.server.app
        await _post(client, saved_event())
        net = FailNet([caller_spoke()], fails=1)
        await _run(mod, app, net)
        cap = mod.ensure_capture(app)
        job = cap.get(REC)
        assert job["state"] == "delete" and job["last_error"] == "delete"
        assert "telnyx-delete FAILED" in caplog.text
        create = [s for s in services if s[1] == "create"]
        assert len(create) == 1 and create[0][0] == "persistent_notification"
        msg = create[0][2]["message"]
        assert "will retry" in msg and CALLER[-4:] not in msg and "Pat" not in msg
        assert create[0][2]["notification_id"].startswith("callcatch_telnyx_delete_failed_")
        assert events and events[0][0] == "callcatch_telnyx_delete_failed" and events[0][1]["terminal"] is False
        await _run(mod, app, net, now=float(job["next_at"]) + 1)
        assert net.deleted == [REC] and cap.get(REC)["deleted"] == "yes"
        dismiss = [s for s in services if s[1] == "dismiss"]
        assert dismiss and dismiss[0][2]["notification_id"] == create[0][2]["notification_id"]


@pytest.mark.asyncio
async def test_failed_delete_terminal_says_manual_cleanup(mod, monkeypatch):
    services: list = []

    async def fake_service(session, domain, service, data=None):
        services.append((domain, service, dict(data or {})))
        return 200, {}

    async def fake_event(session, event_type, data):
        return 200, {}

    monkeypatch.setattr(mod, "ha_call_service", fake_service)
    monkeypatch.setattr(mod, "ha_fire_event", fake_event)
    async with TestClient(TestServer(mod.make_app())) as client:
        app = client.server.app
        await _post(client, saved_event())
        net = FailNet([caller_spoke()], fails=99)
        cap = mod.ensure_capture(app)
        for _ in range(12):
            job = cap.get(REC) or {}
            if job.get("state") == "dead":
                break
            await _run(mod, app, net, now=float(job.get("next_at") or 0) + 1)
        assert cap.get(REC)["state"] == "dead"
        last = [s for s in services if s[1] == "create"][-1][2]["message"]
        assert "gave up" in last and "removed by hand" in last


@pytest.mark.asyncio
async def test_failed_delete_on_dropped_recording_also_alerts(mod, monkeypatch):
    services: list = []

    async def fake_service(session, domain, service, data=None):
        services.append((domain, service, dict(data or {})))
        return 200, {}

    async def fake_event(session, event_type, data):
        return 200, {}

    monkeypatch.setattr(mod, "ha_call_service", fake_service)
    monkeypatch.setattr(mod, "ha_fire_event", fake_event)
    async with TestClient(TestServer(mod.make_app())) as client:
        app = client.server.app
        await _post(client, saved_event())
        net = FailNet([greeting_only()], fails=1)
        await _run(mod, app, net)
        assert [s for s in services if s[1] == "create"]
        assert _outbox(mod, app) == {}


def test_alert_hook_errors_never_break_the_job(tmp_path, caplog):
    import asyncio

    cap = telnyx_capture.Capture(tmp_path, allowed_connections="1000000000000000001")

    async def boom(info):
        raise RuntimeError("x")

    cap.on_delete_failed = boom
    caplog.set_level(logging.INFO)
    asyncio.run(cap._delete_failed("missing", "delete"))
    assert "alert-failed" in caplog.text and "telnyx-delete FAILED" in caplog.text


@pytest.mark.asyncio
async def test_event_allowlist_still_rejects_other_events(mod):
    status, _ = await mod.ha_fire_event(None, "something_else", {})
    assert status == 400
