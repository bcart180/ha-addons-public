"""0.9.3 hardening: badge, reminders, Mark handled, readable transcripts,
(XXX) XXX-XXXX / (•••) •••-1234 display, sensor self-heal.  Fake 555 numbers only."""
from __future__ import annotations

import pathlib
import sys
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import pytest
from aiohttp.test_utils import TestClient, TestServer

APP = pathlib.Path(__file__).resolve().parents[1] / "rootfs" / "app"
sys.path.insert(0, str(APP))

import call_summary  # noqa: E402
import inbox_store  # noqa: E402
import notify_render  # noqa: E402
import reminders  # noqa: E402
import telnyx_capture as cap  # noqa: E402
from test_trust import _load  # noqa: E402

ET = ZoneInfo("America/New_York")


def ts_et(y, mo, d, h, mi=0):
    return datetime(y, mo, d, h, mi, tzinfo=ET).timestamp()


def item(ref="CC-AAAAA", created=None, **kw):
    created = created if created is not None else ts_et(2026, 12, 15, 10)
    base = {
        "voicemail_id": reminders.vid_for(ref),
        "date": datetime.fromtimestamp(created, timezone.utc).isoformat(),
        "transcript": "Caller: Hi, this is Sam, please call me back about the invoice.",
        "caller": "+15555550100",
        "followup_state": "needs_callback",
    }
    base.update(kw)
    return base


# --- display helpers ---------------------------------------------------------

def test_format_phone_runs_spoken_and_typed():
    assert call_summary.format_phone_runs("call 4 1 0 5 5 5 0 1 4 2 today") == "call (410) 555-0142 today"
    assert call_summary.format_phone_runs("at 443 679 0577.") == "at (443) 679-0577."
    assert call_summary.format_phone_runs("+1 410-555-0142") == "(410) 555-0142"
    # Not a NANP number: left alone.
    assert call_summary.format_phone_runs("order 0123456789") == "order 0123456789"
    assert call_summary.format_phone_runs("ref 12345") == "ref 12345"


def test_format_phone_runs_does_not_cross_lines():
    text = "Caller: at 4 1 0\nAssistant: 5 5 5 0 1 4 2"
    assert call_summary.format_phone_runs(text) == text


def test_masked_display():
    assert call_summary.masked_display(call_summary.mask_phone_runs("call 555-555-0142")) == "call (•••) •••-0142"
    assert call_summary.masked_number_display("+15555550142") == "(•••) •••-0142"
    assert call_summary.masked_number_display("12") == ""


# --- transcript turns --------------------------------------------------------

def _w(text, start, step=0.3):
    out, t = [], start
    for tok in text.split():
        out.append({"text": tok, "start": t, "end": t + 0.25})
        t += step
    return out


GREETING = "Hi, you have reached the assistant on a recorded line. How may I help you?"


def test_talk_over_keeps_whole_turns_and_formats_numbers():
    caller = _w("Please call me back at 4 1 0 5 5 5 0 1 4 2 anytime tomorrow.", 6.0)
    agent_talk = _w("Let me get that noted for you.", 6.4)  # overlaps the caller
    result = {
        "text": "x",
        "channels": [
            {"index": 0, "text": GREETING, "words": _w(GREETING, 0.1) + agent_talk},
            {"index": 1, "text": "caller", "words": caller},
        ],
    }
    out = cap.turns_from_stt(result, "dual").splitlines()
    assert out[0] == f"Assistant: {GREETING}"
    assert "Caller: Please call me back at (410) 555-0142 anytime tomorrow." in out
    assert "Assistant: Let me get that noted for you." in out
    assert len(out) == 3


def test_email_transcript_one_paragraph_per_turn_with_callcatch_label():
    row = {"ref": "CC-AAAAA", "created_at": ts_et(2026, 12, 15, 10), "fields": {"caller_id": "+15555550142"},
           "transcript": "Assistant: Hello.\nCaller: Hi\nCaller: call me at 555 555 0199\nmore words\nAssistant: Noted."}
    mail = notify_render.email(row, ["x@proton.me"], "cc@agentmail.to", include_number=False)
    text = mail["text"]
    assert "CallCatch: Hello.\n\nCaller: Hi call me at (•••) •••-0199 more words\n\nCallCatch: Noted." in text
    assert "555 555 0199" not in text and "555 555 0199" not in mail["html"]
    assert "(•••) •••-0142" in text


# --- push payloads -----------------------------------------------------------

def test_push_has_actions_badge_and_tag():
    row = {"ref": "CC-AAAAA", "fields": {"caller_name": "Sam Example", "callback_requested": True}}
    p = notify_render.push(row, badge=3)
    d = p["data"]
    assert d["tag"] == "callcatch-CC-AAAAA" and d["push"]["badge"] == 3
    assert d["push"]["interruption-level"] == "time-sensitive"
    assert d["actions"][0] == {"action": "CALLCATCH_HANDLED_CC-AAAAA", "title": "Mark handled"}
    assert d["actions"][1]["action"] == "URI" and "tel:" not in str(d)
    assert "5555" not in str(p)
    assert notify_render.push(row, quiet=True)["data"]["push"]["interruption-level"] == "passive"
    rem = notify_render.push(row, reminder=2, badge=1)
    assert rem["title"].startswith("CallCatch reminder:") and rem["data"]["tag"] == "callcatch-CC-AAAAA"


def test_push_unknown_caller_shows_masked_number():
    row = {"ref": "CC-AAAAA", "fields": {"caller_id": "+15555550142"}}
    assert notify_render.push(row)["title"] == "CallCatch: (•••) •••-0142"


def test_commands():
    assert notify_render.badge_command(4) == {"message": "delete_alert", "data": {"push": {"badge": 4}}}
    assert notify_render.clear_command("CC-AAAAA") == {"message": "clear_notification",
                                                       "data": {"tag": "callcatch-CC-AAAAA"}}


# --- reminder schedule -------------------------------------------------------

def test_first_reminder_two_hours_then_slots():
    created = ts_et(2026, 12, 15, 10)
    first = reminders.next_reminder(created, 0)
    assert first == ts_et(2026, 12, 15, 12)
    assert reminders.next_reminder(created, 1, first) == ts_et(2026, 12, 15, 18)
    assert reminders.next_reminder(created, 2, ts_et(2026, 12, 15, 18)) == ts_et(2026, 12, 16, 9)
    assert reminders.next_reminder(created, reminders.MAX_REMINDERS, 0) is None


def test_late_night_call_waits_for_morning():
    created = ts_et(2026, 12, 15, 22, 30)
    assert reminders.next_reminder(created, 0) == ts_et(2026, 12, 16, 9)


def test_plan_tracks_new_calls_only_and_reminds_once_due():
    epoch = ts_et(2026, 12, 15, 9)
    data = {"epoch": epoch, "calls": {}}
    old = item("CC-OLDAA", created=ts_et(2026, 12, 14, 10))
    new = item("CC-NEWAA", created=ts_et(2026, 12, 15, 10))
    acts = reminders.plan(data, [old, new], ts_et(2026, 12, 15, 10, 5))
    assert [a["kind"] for a in acts] == ["badge"] and acts[0]["count"] == 2
    assert "CC-OLDAA" not in data["calls"] and "CC-NEWAA" in data["calls"]
    assert reminders.plan(data, [old, new], ts_et(2026, 12, 15, 11)) == []
    acts = reminders.plan(data, [old, new], ts_et(2026, 12, 15, 12, 1))
    assert [(a["kind"], a.get("ref"), a.get("n")) for a in acts] == [("remind", "CC-NEWAA", 1)]
    # Not again until the 18:00 slot.
    assert reminders.plan(data, [old, new], ts_et(2026, 12, 15, 17)) == []


def test_plan_clears_handled_call_once_and_updates_badge():
    epoch = ts_et(2026, 12, 15, 9)
    data = {"epoch": epoch, "calls": {}}
    new = item("CC-NEWAA", created=ts_et(2026, 12, 15, 10))
    reminders.plan(data, [new], ts_et(2026, 12, 15, 10, 5))
    done = dict(new, followup_state="done")
    acts = reminders.plan(data, [done], ts_et(2026, 12, 15, 10, 6))
    assert [(a["kind"], a.get("ref"), a.get("count")) for a in acts] == [("clear", "CC-NEWAA", None), ("badge", None, 0)]
    assert reminders.plan(data, [done], ts_et(2026, 12, 15, 12, 6)) == []


def test_plan_never_sends_reminders_at_night():
    data = {"epoch": 0, "calls": {"CC-NEWAA": {"created": ts_et(2026, 12, 15, 10), "sent": 1, "last": 0,
                                               "next": ts_et(2026, 12, 15, 18), "open": True}}, "badge": 1}
    new = item("CC-NEWAA", created=ts_et(2026, 12, 15, 10))
    assert reminders.plan(data, [new], ts_et(2026, 12, 15, 23)) == []


def test_state_file_roundtrip(tmp_path):
    st = reminders.ReminderState(tmp_path / "reminders.json")
    data = st.load(100.0)
    assert data["epoch"] == 100.0
    data["badge"] = 2
    st.save(data)
    assert st.load(999.0) == {"epoch": 100.0, "badge": 2, "calls": {}}


# --- Mark handled ------------------------------------------------------------

def test_store_mark_handled_closes_pending_callback(tmp_path):
    store = inbox_store.VoicemailStore(tmp_path / "inbox.json", tmp_path / "audio")
    saved = store.upsert(inbox_store.item_from_payload({"voicemail_id": "pa-cc-aaaaa", "call_id": "pa-cc-aaaaa",
                                                        "from": "+15555550120", "transcript_text": "Caller: hi"}))
    store.request_callback(saved["voicemail_id"], actor="agent")
    row = next(i for i in store.list_items() if i["voicemail_id"] == "pa-cc-aaaaa")
    assert inbox_store.triage_bucket(row) == "waiting"
    res = store.mark_handled("pa-cc-aaaaa")
    assert res["changed"] is True
    row = next(i for i in store.list_items() if i["voicemail_id"] == "pa-cc-aaaaa")
    assert inbox_store.triage_bucket(row) == "handled" and row["heard"] is True
    assert row["callback_status"] == ""
    assert store.mark_handled("pa-cc-aaaaa")["changed"] is False
    assert store.mark_handled("pa-cc-zzzzz") is None


@pytest.mark.asyncio
async def test_notification_action_marks_handled_and_ignores_others(monkeypatch, tmp_path):
    mod = _load(monkeypatch, tmp_path)
    async with TestClient(TestServer(mod.make_app())) as client:
        app = client.server.app
        store = mod.ensure_runtime(app)
        store.upsert(inbox_store.item_from_payload({"voicemail_id": "pa-cc-aaaaa", "call_id": "pa-cc-aaaaa",
                                                    "from": "+15555550120", "transcript_text": "Caller: hi"}))
        assert (await mod.handle_notification_action(app, {"action": "SOMETHING_ELSE"}))["ignored"] is True
        assert (await mod.handle_notification_action(app, {"action": "CALLCATCH_HANDLED_cc-aaaaa"}))["ignored"]
        assert (await mod.handle_notification_action(app, "bad"))["ignored"] is True
        res = await mod.handle_notification_action(app, {"action": "CALLCATCH_HANDLED_CC-AAAAA"})
        assert res == {"ok": True, "changed": True}
        row = next(i for i in store.list_items() if i["voicemail_id"] == "pa-cc-aaaaa")
        assert inbox_store.triage_bucket(row) == "handled"
        assert (await mod.handle_notification_action(app, {"action": "CALLCATCH_HANDLED_CC-ZZZZZ"}))["error"] == "not-found"


@pytest.mark.asyncio
async def test_reminder_tick_respects_gate_and_sends_badge(monkeypatch, tmp_path):
    mod = _load(monkeypatch, tmp_path)
    sent = []

    async def fake_service(_session, domain, service, data):
        sent.append((domain, service, data))
        return 200, {}

    async def gate_dry(_app):
        return "dry_run"

    async def gate_send(_app):
        return "send"

    mod.ha_call_service = fake_service
    monkeypatch.setattr(mod, "PUSH_SERVICE", "mobile_app_test_phone")
    async with TestClient(TestServer(mod.make_app())) as client:
        app = client.server.app
        store = mod.ensure_runtime(app)
        store.upsert(inbox_store.item_from_payload({"voicemail_id": "pa-cc-aaaaa", "call_id": "pa-cc-aaaaa",
                                                    "from": "+15555550120", "transcript_text": "Caller: hi"}))
        mod.notify_gate = gate_dry
        assert await mod.reminder_tick(app) == [] and sent == []
        mod.notify_gate = gate_send
        mod._box(app)["reminder_tick_at"] = None
        acts = await mod.reminder_tick(app)
        assert [a["kind"] for a in acts] == ["badge"]
        assert sent[-1][0] == "notify" and sent[-1][2]["message"] == "delete_alert"
        # Throttled: a second tick inside the minute does nothing.
        assert await mod.reminder_tick(app) == []
