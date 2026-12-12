"""0.8.12 SA re-gate fixes: H1, M1, L1, L3, event payload.  Fake data only."""
from __future__ import annotations

import pytest
from aiohttp.test_utils import TestClient, TestServer

from test_telnyx_capture import CALLER, REC, _post, saved_event  # puts rootfs/app on sys.path
from test_telnyx_capture import mod as _mod_fixture_def
from test_no_transcript_and_delete_alert import FailNet, _outbox, _run, greeting_only

import agent_calls  # noqa: E402
import telnyx_capture  # noqa: E402

_mod_fixture = _mod_fixture_def.__wrapped__


@pytest.fixture
def mod(monkeypatch, tmp_path):
    return _mod_fixture(monkeypatch, tmp_path)


def _quiet_ha(mod, monkeypatch):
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
    return services, events


@pytest.mark.asyncio
async def test_h1_dropped_job_with_terminal_delete_never_surfaces(mod, monkeypatch):
    services, events = _quiet_ha(mod, monkeypatch)
    async with TestClient(TestServer(mod.make_app())) as client:
        app = client.server.app
        await _post(client, saved_event())
        net = FailNet([greeting_only()], fails=99)
        cap = mod.ensure_capture(app)
        for _ in range(14):
            job = cap.get(REC) or {}
            if job.get("state") == "dead":
                break
            await _run(mod, app, net, now=float(job.get("next_at") or 0) + 1)
        job = cap.get(REC)
        assert job["state"] == "dead" and job["dropped"] is True
        # More ticks after terminal: still nothing surfaces.
        for _ in range(3):
            await _run(mod, app, net, now=float(job.get("done_at") or 0) + 3600)
        assert _outbox(mod, app) == {}
        assert mod.ensure_runtime(app).list_items() == []
        assert mod.ensure_agent(app)[0].all() == []
        assert not cap.get(REC).get("surfaced") and not cap.get(REC).get("ref")
        assert [s for s in services if s[1] == "create"]  # the failed delete is still loud


@pytest.mark.asyncio
async def test_delete_event_payload_has_no_pii(mod, monkeypatch):
    _services, events = _quiet_ha(mod, monkeypatch)
    async with TestClient(TestServer(mod.make_app())) as client:
        app = client.server.app
        await _post(client, saved_event())
        await _run(mod, app, FailNet([greeting_only()], fails=1))
        assert events
        name, payload = events[0]
        assert name == "callcatch_telnyx_delete_failed"
        assert set(payload) == {"recording", "code", "tries", "terminal"}
        assert len(payload["recording"]) <= 8 and CALLER[-4:] not in str(payload)


@pytest.mark.asyncio
async def test_l3_no_key_alerts_once_not_every_retry(tmp_path):
    cap = telnyx_capture.Capture(tmp_path, allowed_connections="1000000000000000001")
    calls: list = []

    async def hook(info):
        calls.append(info["code"])

    cap.on_delete_failed = hook
    with telnyx_capture.exclusive_lock(cap.lock_path):
        data = cap._read()
        data["jobs"]["j1"] = dict(telnyx_capture._blank_job("j1", 0.0), state="delete", recording_id=REC)
        cap._write(data)
    for _ in range(3):
        await cap._delete_failed("j1", "no-key")
    assert calls == ["no-key"]
    await cap._delete_failed("j1", "delete")
    assert calls == ["no-key", "delete"]


def test_l1_greeting_check_is_anchored_to_the_opening():
    late = ("hello this is Pat calling about the roof estimate we talked about last week and I "
            "wanted to say you have reached the end of my message").split()
    words = [{"text": w, "start": 0.1 * i} for i, w in enumerate(late)]
    result = {"channels": [{"index": 0, "text": " ".join(late), "words": words},
                           {"index": 1, "text": "", "words": []}]}
    assert telnyx_capture.caller_speech(result, "dual", " ".join(late)) is True
    assert telnyx_capture.caller_speech(greeting_only(), "dual", "x") is False


def test_m1_dropped_caller_id_row_is_pruned_after_grace(tmp_path):
    calls = agent_calls.AgentCalls(tmp_path / "calls.json")
    row = calls.touch("e" * 32, caller_hint=CALLER)["row"]
    with agent_calls.exclusive_lock(calls.lock_path):
        data = calls._read()
        r = data["calls"]["e" * 32]
        r.update(state=agent_calls.STATE_FINAL, finalized_at=1000.0, dropped_no_transcript=True)
        calls._write(data)
    with agent_calls.exclusive_lock(calls.lock_path):
        data = calls._read()
        calls._prune(data, 1000.0 + agent_calls.KEEP_DROPPED_S - 10)
        assert "e" * 32 in data["calls"]
        calls._prune(data, 1000.0 + agent_calls.KEEP_DROPPED_S + 10)
        assert "e" * 32 not in data["calls"]
    assert row["ref"]
