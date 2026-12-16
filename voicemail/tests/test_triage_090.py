"""0.9.0 triage buckets, stale-callback ageing, sensor counts, no-speech purge."""
import pathlib
import sys
from datetime import datetime, timedelta, timezone

APP = pathlib.Path(__file__).resolve().parents[1] / "rootfs" / "app"
sys.path.insert(0, str(APP))

import inbox_store  # noqa: E402

NOW = datetime(2026, 12, 13, 4, 0, tzinfo=timezone.utc)


def row(days_ago=0.0, **kw):
    base = {
        "voicemail_id": kw.pop("vid", "v1"),
        "date": (NOW - timedelta(days=days_ago)).isoformat(),
        "transcript": "Caller: Hi, this is Sam, please call me back about the invoice.",
        "caller": "+15555550100",
    }
    base.update(kw)
    return base


def test_bucket_action_for_fresh_callback():
    assert inbox_store.triage_bucket(row(1, followup_state="needs_callback"), NOW) == "action"
    assert inbox_store.triage_bucket(row(1, followup_state="new"), NOW) == "action"


def test_bucket_older_after_stale_days():
    """0.9.9: no running aging.  Without a fixed cutoff an old call still needs action."""
    inbox_store.set_badge_cutoff(None)
    old = row(inbox_store.STALE_DAYS + 1, followup_state="needs_callback")
    assert inbox_store.triage_bucket(old, NOW) == "action"


def test_bucket_waiting_handled_spam():
    assert inbox_store.triage_bucket(row(1, followup_state="queued"), NOW) == "waiting"
    assert inbox_store.triage_bucket(row(40, followup_state="queued"), NOW) == "waiting"
    for st in ("seen", "fyi", "done", "returned", "cancelled"):
        assert inbox_store.triage_bucket(row(1, followup_state=st), NOW) == "handled"
    assert inbox_store.triage_bucket(row(1, followup_state="spam"), NOW) == "spam"
    assert inbox_store.triage_bucket(row(1, trust_verdict="blocked"), NOW) == "spam"


def test_unknown_date_never_stale():
    r = row(0, followup_state="needs_callback")
    r["date"] = ""
    assert inbox_store.is_stale(r, NOW) is False
    assert inbox_store.triage_bucket(r, NOW) == "action"


def test_stored_state_untouched_by_bucket():
    r = row(30, followup_state="needs_callback")
    inbox_store.triage_bucket(r, NOW)
    assert r["followup_state"] == "needs_callback"


def test_sensor_state_counts():
    items = [
        row(1, vid="a", followup_state="needs_callback"),
        row(30, vid="b", followup_state="needs_callback"),
        row(1, vid="c", followup_state="done"),
        row(1, vid="d", followup_state="queued"),
    ]
    attrs = inbox_store.sensor_state(items)["attributes"]
    for key in ("needs_action", "waiting", "handled", "spam", "older", "last_call_at"):
        assert key in attrs
    assert attrs["waiting"] == 1
    assert attrs["handled"] == 1
    assert attrs["older"] == 0 and attrs["needs_action"] == 2  # 0.9.9: the 30-day call still needs action
    assert attrs["last_call_at"]


def test_no_caller_speech_row():
    assert inbox_store.no_caller_speech_row({"voicemail_id": "x", "transcript": "", "snippet": ""}) is True
    assert inbox_store.no_caller_speech_row({"voicemail_id": "x", "transcript": "  ", "has_audio": True}) is False
    assert inbox_store.no_caller_speech_row({"voicemail_id": "x", "transcript": "", "source": "phone_agent"}) is True
    assert inbox_store.no_caller_speech_row({"voicemail_id": "x", "transcript": "Caller: call me", "source": "phone_agent"}) is False
    assert inbox_store.no_caller_speech_row({"voicemail_id": "x", "transcript": "", "callback_status": "pending"}) is False
    assert inbox_store.no_caller_speech_row(row(1)) is False


def test_purge_no_speech(tmp_path):
    store = inbox_store.VoicemailStore(tmp_path / "inbox.json", tmp_path / "audio")
    store.upsert(inbox_store.item_from_payload({"voicemail_id": "keep", "transcript": "Caller: hello, call me back"}))
    store.upsert(inbox_store.item_from_payload({"voicemail_id": "drop", "transcript": ""}))
    assert store.purge_no_speech() == 1
    ids = {i["voicemail_id"] for i in store.list_items()}
    assert ids == {"keep"}
    assert store.purge_no_speech() == 0


def test_ui_triage_chips_and_health():
    html = (APP / "static" / "index.html").read_text(encoding="utf-8")
    js = (APP / "static" / "app.js").read_text(encoding="utf-8")
    for f in ("action", "waiting", "handled", "spam", "older", "all"):
        assert 'data-filter="%s"' % f in html
    assert 'data-filter="action" aria-pressed="true"' in html
    assert 'id="health"' in html
    assert 'let listFilter = "action";' in js
    assert 'api("api/diag")' in js
    css = (APP / "static" / "style.css").read_text(encoding="utf-8").lower()
    for bad in ("orange", "#ff9", "#ffa", "#f90", "#fa0", "amber"):
        assert bad not in css.split("0.9.0 triage")[1]
