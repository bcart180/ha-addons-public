"""0.9.9: calls stay on the badge until marked handled; calls that aged out before 0.9.9 stay excluded.

Fake data only.
"""
import pathlib
import sys
from datetime import datetime, timedelta, timezone

import pytest

APP = pathlib.Path(__file__).resolve().parents[1] / "rootfs" / "app"
sys.path.insert(0, str(APP))

import inbox_store  # noqa: E402
import reminders  # noqa: E402

FIRST_START = datetime(2026, 12, 16, 1, 30, tzinfo=timezone.utc)  # 2026-12-15 20:30 ET


@pytest.fixture(autouse=True)
def _reset_cutoff():
    inbox_store.set_badge_cutoff(None)
    yield
    inbox_store.set_badge_cutoff(None)


def row(when: datetime, vid="pa-cc-aaaaa", **kw):
    base = {
        "voicemail_id": vid,
        "date": when.isoformat(),
        "transcript": "Caller: Hi, this is Sam, please call me back about the invoice.",
        "caller": "+15555550100",
        "followup_state": "needs_callback",
    }
    base.update(kw)
    return base


def test_cutoff_is_fixed_once_at_first_start_and_reused(tmp_path):
    cutoff = inbox_store.load_or_create_badge_cutoff(tmp_path, FIRST_START)
    assert cutoff == FIRST_START - timedelta(days=14)
    assert (tmp_path / inbox_store.BADGE_CUTOFF_FILE).exists()
    again = inbox_store.load_or_create_badge_cutoff(tmp_path, FIRST_START + timedelta(days=30))
    assert again == cutoff  # a later restart does not move it


def test_calls_counted_at_the_change_stay_counted_past_14_days(tmp_path):
    inbox_store.load_or_create_badge_cutoff(tmp_path, FIRST_START)
    recent = row(FIRST_START - timedelta(days=3))
    thirteen = row(FIRST_START - timedelta(days=13))
    later = FIRST_START + timedelta(days=60)
    for item in (recent, thirteen):
        assert inbox_store.triage_bucket(item, later) == "action"
    assert reminders.badge_count([recent, thirteen], later) == 2


def test_calls_arriving_after_the_change_stay_counted(tmp_path):
    inbox_store.load_or_create_badge_cutoff(tmp_path, FIRST_START)
    new = row(FIRST_START + timedelta(hours=2))
    assert inbox_store.triage_bucket(new, FIRST_START + timedelta(days=90)) == "action"


def test_dec_1_calls_that_already_aged_out_stay_excluded(tmp_path):
    inbox_store.load_or_create_badge_cutoff(tmp_path, FIRST_START)
    dec1 = [row(datetime(2026, 12, 1, 22, m, tzinfo=timezone.utc), vid=f"pa-cc-dec{m:02d}") for m in (1, 2, 3, 4)]
    for item in dec1:
        assert inbox_store.triage_bucket(item, FIRST_START) == "older"
        assert inbox_store.triage_bucket(item, FIRST_START + timedelta(days=365)) == "older"
    assert reminders.badge_count(dec1, FIRST_START) == 0
    attrs = inbox_store.sensor_state(dec1)["attributes"]
    assert attrs["older"] == 4 and attrs["needs_action"] == 0


def test_handled_calls_leave_the_badge_whatever_their_age(tmp_path):
    inbox_store.load_or_create_badge_cutoff(tmp_path, FIRST_START)
    old_but_counted = row(FIRST_START - timedelta(days=10))
    assert reminders.badge_count([old_but_counted], FIRST_START + timedelta(days=40)) == 1
    for st in ("done", "seen", "returned"):
        assert reminders.badge_count([{**old_but_counted, "followup_state": st}], FIRST_START + timedelta(days=40)) == 0


def test_waiting_callbacks_are_unchanged(tmp_path):
    inbox_store.load_or_create_badge_cutoff(tmp_path, FIRST_START)
    queued_old = row(datetime(2026, 12, 1, 22, 3, tzinfo=timezone.utc), followup_state="queued")
    assert inbox_store.triage_bucket(queued_old, FIRST_START) == "waiting"
    # 0.9.10: the badge counts Needs action only, so a Waiting call is not on it.
    assert reminders.badge_count([queued_old], FIRST_START) == 0
    assert reminders.needs_bryson(queued_old, FIRST_START)  # still reminded


def test_persistent_push_follows_the_badge_rule(tmp_path):
    """A tracked call is cleared from the phone only when handled, not when it passes 14 days."""
    inbox_store.load_or_create_badge_cutoff(tmp_path, FIRST_START)
    created = FIRST_START - timedelta(days=2)
    item = row(created, vid="pa-cc-pusha")
    data = {"epoch": (FIRST_START - timedelta(days=5)).timestamp(), "calls": {}, "badge": None}
    reminders.plan(data, [item], FIRST_START.timestamp())
    assert "CC-PUSHA" in data["calls"]
    later = (FIRST_START + timedelta(days=30)).timestamp()
    acts = reminders.plan(data, [item], later)
    assert not any(a["kind"] == "clear" for a in acts)
    assert data["calls"]["CC-PUSHA"]["open"] is True
    assert reminders.badge_count([item], datetime.fromtimestamp(later, timezone.utc)) == 1
    acts = reminders.plan(data, [{**item, "followup_state": "done"}], later + 60)
    assert [a["kind"] for a in acts if a["kind"] == "clear"] == ["clear"]


def test_unreadable_cutoff_file_never_brings_aged_calls_back(tmp_path):
    (tmp_path / inbox_store.BADGE_CUTOFF_FILE).write_text("{broken", encoding="utf-8")
    restart = FIRST_START + timedelta(days=10)
    cutoff = inbox_store.load_or_create_badge_cutoff(tmp_path, restart)
    assert cutoff == restart - timedelta(days=14)
    assert (tmp_path / inbox_store.BADGE_CUTOFF_FILE).read_text(encoding="utf-8") == "{broken"
    assert inbox_store.triage_bucket(row(restart - timedelta(days=15)), restart) == "older"


def test_row_without_a_date_is_counted(tmp_path):
    inbox_store.load_or_create_badge_cutoff(tmp_path, FIRST_START)
    item = row(FIRST_START)
    item["date"] = ""
    assert inbox_store.triage_bucket(item, FIRST_START + timedelta(days=90)) == "action"
