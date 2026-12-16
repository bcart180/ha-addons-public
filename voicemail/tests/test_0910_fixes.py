"""0.9.10: double "(" in masked transcript numbers, one badge number, dead-job times in diag.

Fake data only (555-01xx numbers).
"""
import json
import pathlib
import sys
from datetime import datetime, timedelta, timezone

import pytest

APP = pathlib.Path(__file__).resolve().parents[1] / "rootfs" / "app"
sys.path.insert(0, str(APP))

import call_summary  # noqa: E402
import inbox_store  # noqa: E402
import notify_outbox  # noqa: E402
import notify_render  # noqa: E402
import reminders  # noqa: E402

MASKED = "(•••) •••-0142"


def shown(text: str) -> str:
    return notify_render.show_numbers(text, include_number=False)


@pytest.mark.parametrize("text,expected", [
    ("My number is (410) 555-0142.", f"My number is {MASKED}."),
    ("My number is (410)555-0142.", f"My number is {MASKED}."),
    ("call 410-555-0142", f"call {MASKED}"),
    ("call 410.555.0142", f"call {MASKED}"),
    ("call +1 410 555 0142", f"call {MASKED}"),
    ("call +1 (410) 555-0142", f"call {MASKED}"),
    ("call 1-410-555-0142", f"call {MASKED}"),
    ("call 1 (410) 555-0142", f"call {MASKED}"),
    ("My number is (410) 555-0142 ext 12", f"My number is {MASKED}"),
    ("((410) 555-0142)", "(" + MASKED + ")"),
])
def test_masked_numbers_have_one_opening_parenthesis(text, expected):
    out = shown(text)
    assert out == expected
    if not text.startswith("(("):
        assert "((" not in out
    assert "555" not in out and "410" not in out


def test_mask_phone_runs_drops_the_callers_opening_parenthesis():
    assert call_summary.mask_phone_runs("My number is (410) 555-0142.") == "My number is •••0142."
    assert call_summary.mask_phone_runs("call (410) 555-0142 x12") == "call •••0142"


def test_parenthesis_not_touching_a_number_is_kept():
    assert shown("See note (about the invoice) and call 410-555-0142") == f"See note (about the invoice) and call {MASKED}"


def test_full_number_email_is_unchanged():
    assert notify_render.show_numbers("My number is (410) 555-0142.", include_number=True) == "My number is (410) 555-0142."


def test_email_transcript_shows_one_parenthesis():
    row = {
        "ref": "CC-TESTA",
        "transcript": "CallCatch: What is the best number?\nCaller: My number is (410) 555-0142.",
        "fields": {"caller_id": "+14105550142"},
    }
    lines = notify_render.transcript_lines(row, include_number=False)
    blob = "\n".join(lines)
    assert "((" not in blob
    assert MASKED in blob


FIRST_START = datetime(2026, 12, 16, 1, 30, tzinfo=timezone.utc)


@pytest.fixture
def cutoff(tmp_path):
    inbox_store.set_badge_cutoff(None)
    inbox_store.load_or_create_badge_cutoff(tmp_path, FIRST_START)
    yield
    inbox_store.set_badge_cutoff(None)


def _row(vid, when, **kw):
    base = {"voicemail_id": vid, "date": when.isoformat(), "transcript": "Caller: please call me back.",
            "caller": "+15555550100", "followup_state": "needs_callback"}
    base.update(kw)
    return base


def test_badge_counts_needs_action_only(cutoff):
    recent = FIRST_START - timedelta(days=1)
    items = [
        _row("pa-cc-actna", recent),
        _row("pa-cc-actnb", recent),
        _row("pa-cc-waita", recent, followup_state="queued"),
        _row("pa-cc-waitb", recent, followup_state="draft_ready"),
        _row("pa-cc-donea", recent, followup_state="done"),
        _row("pa-cc-oldaa", datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)),  # before the fixed cutoff
    ]
    buckets = [inbox_store.triage_bucket(i, FIRST_START) for i in items]
    assert buckets == ["action", "action", "waiting", "waiting", "handled", "older"]
    assert reminders.badge_count(items, FIRST_START) == 2


def test_dead_jobs_listed_with_times_and_no_payload(tmp_path):
    box = notify_outbox.Outbox(tmp_path / "notify_outbox.json")
    assert box.enqueue("email", "CC-DEADA", {"subject": "secret body", "text": "caller said things"})
    data = json.loads((tmp_path / "notify_outbox.json").read_text())
    job = data["jobs"]["email:CC-DEADA"]
    job.update(status="dead", last_code="http-403", attempts=12, done_at=job["created_at"] + 60)
    (tmp_path / "notify_outbox.json").write_text(json.dumps(data))
    assert box.enqueue("email", "CC-LIVEA", {"subject": "x"})
    dead = box.dead_jobs()
    assert len(dead) == 1
    d = dead[0]
    assert d["kind"] == "email" and d["ref"] == "CC-DEADA" and d["code"] == "http-403" and d["attempts"] == 12
    assert d["created_at"].endswith("+00:00") and d["done_at"] > d["created_at"]
    assert "payload" not in d and "secret" not in json.dumps(dead)
