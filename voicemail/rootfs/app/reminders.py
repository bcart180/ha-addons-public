"""Missed-call reminders and the app-icon badge (CallCatch 0.9.3).

Output-side logic only.  It takes inbox rows in, returns what to send, and
keeps a small JSON state file.  It knows nothing about Home Assistant, the
Companion app, Telnyx or email, so the same module can drive any push channel
(the server wires it to notify.<mobile_app>).

* Badge: the number of calls in triage 'action' (Needs action), the same
  number the panel badge and Home Base chip show (0.9.10; before, 'action'
  plus 'waiting').  Sent silently whenever it changes.
* Reminder: a call that arrived after reminders were switched on and is still
  unhandled gets its notification re-sent (same tag, so it replaces rather
  than stacks): 2 hours after the call, then at 09:00 and 18:00 ET, at most
  MAX_REMINDERS times.  Nothing is sent 21:00-08:00 ET.
* Clear: when a tracked call is handled, spam, gone or older, its notification
  is removed once.

Rows created before the state file existed are never reminded about (no
backlog storm on first start); they still count toward the badge.
"""
from __future__ import annotations

import json
import pathlib
import re
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

import inbox_store
from inbox_store import atomic_write_bytes, exclusive_lock

TZ = ZoneInfo("America/New_York")
UNHANDLED = ("action", "waiting")
FIRST_AFTER_S = 2 * 3600
SLOTS_ET = ((9, 0), (18, 0))
DAY_START_H, DAY_END_H = 8, 21
MAX_REMINDERS = 6
MAX_TRACKED = 200
_VID_RE = re.compile(r"^pa-cc-([a-z0-9]{5})$")
_REF_RE = re.compile(r"^CC-([A-Z0-9]{5})$")


def ref_for(item: dict) -> str:
    """CC-XXXXX for a phone-agent row, else ""."""
    m = _VID_RE.fullmatch(str(item.get("voicemail_id") or ""))
    return f"CC-{m.group(1).upper()}" if m else ""


def vid_for(ref: str) -> str:
    m = _REF_RE.fullmatch(str(ref or ""))
    return f"pa-cc-{m.group(1).lower()}" if m else ""


def needs_bryson(item: dict, now: datetime | None = None) -> bool:
    return inbox_store.triage_bucket(item, now) in UNHANDLED


def badge_count(items: list[dict], now: datetime | None = None) -> int:
    """0.9.10: every badge (iPhone app icon, sensor badge attribute, panel badge,
    Home Base chip) shows the Needs action count only.  Waiting calls are not
    counted.  The 0.9.9 fixed cutoff still applies through triage_bucket."""
    clock = now or datetime.now(timezone.utc)
    return sum(1 for item in items
               if isinstance(item, dict) and inbox_store.triage_bucket(item, clock) == "action")


def in_send_window(ts: float) -> bool:
    local = datetime.fromtimestamp(ts, timezone.utc).astimezone(TZ)
    return DAY_START_H <= local.hour < DAY_END_H


def next_slot_after(ts: float) -> float:
    """The first 09:00 or 18:00 ET strictly after ts."""
    local = datetime.fromtimestamp(ts, timezone.utc).astimezone(TZ)
    for day in range(0, 3):
        base = (local + timedelta(days=day)).date()
        for hour, minute in SLOTS_ET:
            cand = datetime(base.year, base.month, base.day, hour, minute, tzinfo=TZ)
            if cand.timestamp() > ts:
                return cand.timestamp()
    return ts + 86400.0


def next_reminder(created_ts: float, sent: int, last_ts: float = 0.0) -> float | None:
    """When reminder number sent+1 is due, or None when no more are allowed."""
    if sent >= MAX_REMINDERS:
        return None
    if sent == 0:
        first = created_ts + FIRST_AFTER_S
        return first if in_send_window(first) else next_slot_after(first)
    return next_slot_after(max(last_ts, created_ts + FIRST_AFTER_S))


class ReminderState:
    """{epoch, badge, calls: {ref: {created, sent, last, next, open}}} in one JSON file."""

    def __init__(self, path: pathlib.Path) -> None:
        self.path = pathlib.Path(path)
        self.lock_path = self.path.with_suffix(self.path.suffix + ".lock")

    def _read(self) -> dict:
        try:
            data = json.loads(self.path.read_text("utf-8"))
        except (OSError, ValueError):
            data = {}
        if not isinstance(data, dict):
            data = {}
        if not isinstance(data.get("calls"), dict):
            data["calls"] = {}
        return data

    def _write(self, data: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_bytes(self.path, json.dumps(data, separators=(",", ":"), sort_keys=True).encode("utf-8"))

    def load(self, now_ts: float) -> dict:
        with exclusive_lock(self.lock_path):
            data = self._read()
            if not isinstance(data.get("epoch"), (int, float)):
                data["epoch"] = float(now_ts)
                self._write(data)
            return data

    def save(self, data: dict) -> None:
        calls = data.get("calls") or {}
        if len(calls) > MAX_TRACKED:
            keep = sorted(calls.items(), key=lambda kv: float(kv[1].get("created") or 0))[-MAX_TRACKED:]
            data["calls"] = dict(keep)
        with exclusive_lock(self.lock_path):
            self._write(data)


def _created_ts(item: dict) -> float:
    when = inbox_store._parse_iso(item.get("date"))
    return when.timestamp() if when is not None else 0.0


def plan(data: dict, items: list[dict], now_ts: float) -> list[dict]:
    """What to send now.  Mutates data to the state after a successful send;
    the caller saves it only when every send went through (else it retries).

    Each action is {"kind": "remind"|"clear"|"badge", "ref", "item", "n", "count"}."""
    now = datetime.fromtimestamp(now_ts, timezone.utc)
    epoch = float(data.get("epoch") or now_ts)
    calls: dict[str, Any] = data.setdefault("calls", {})
    by_ref = {}
    for item in items:
        if isinstance(item, dict):
            ref = ref_for(item)
            if ref:
                by_ref[ref] = item
    actions: list[dict] = []
    for ref, item in by_ref.items():
        if ref in calls:
            continue
        created = _created_ts(item)
        if created < epoch or not needs_bryson(item, now):
            continue
        calls[ref] = {"created": created, "sent": 0, "last": 0.0,
                      "next": next_reminder(created, 0), "open": True}
    for ref, st in list(calls.items()):
        if not st.get("open"):
            continue
        item = by_ref.get(ref)
        if item is None or not needs_bryson(item, now):
            st["open"] = False
            st["next"] = None
            actions.append({"kind": "clear", "ref": ref})
            continue
        due = st.get("next")
        if due is None or now_ts < float(due) or not in_send_window(now_ts):
            continue
        st["sent"] = int(st.get("sent") or 0) + 1
        st["last"] = now_ts
        st["next"] = next_reminder(float(st.get("created") or now_ts), st["sent"], now_ts)
        actions.append({"kind": "remind", "ref": ref, "item": item, "n": st["sent"]})
    count = badge_count(items, now)
    if data.get("badge") != count:
        data["badge"] = count
        actions.append({"kind": "badge", "count": count})
    return actions
