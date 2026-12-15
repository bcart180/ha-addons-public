"""Optional GDIT work notice (0.8.8, redacted 0.8.11, callback number 0.9.5).

Off unless gdit_work_copy is on.  A notice is considered for every call that
is finalized while person.bryson is in the Home Assistant Work zone (zone.work).
0.9.5: it no longer waits for, or depends on, the Proton email, so a blocked
Proton route cannot silence it.  The body is the caller's name, the full
callback number, the 24-hour ET time, voicemail left yes/no and a short neutral
synopsis.  No transcript, audio, or link.  Logs are reason codes only; names,
numbers, and the work address are never logged.
"""
from __future__ import annotations


WORK_PERSON = "person.bryson"
WORK_ZONE_ID = "zone.work"
# person.<id> state when inside zone.work, whose friendly name is "Work".
# Comparison is case-insensitive.  "home", "not_home", and other zones do not pass.
# Membership in zone.work is also required via that zone's persons attribute,
# so a second zone named "Work" does not pass.
WORK_ZONE_STATES = frozenset({"work"})
# Single source for the pinned work recipient.  Do not duplicate this value
# in docs, changelog, or other modules.
GDIT_RECIPIENT = "bryson.carter@gdit.com"
GDIT_STALE_S = 15 * 60

# Reason codes.  Logs and tests only ever carry one of these.
REASONS = frozenset({
    "ok",
    "disabled",
    "work_unknown",
    "not_at_work",
    "dry_run",
    "stale",
})


def _in_work_zone(zone_persons: object | None) -> str:
    """``ok`` if WORK_PERSON is listed, ``work_unknown`` if unreadable, else ``not_at_work``."""
    if zone_persons is None:
        return "work_unknown"
    if not isinstance(zone_persons, (list, tuple)):
        return "work_unknown"
    wanted = WORK_PERSON.casefold()
    for raw in zone_persons:
        if str(raw).strip().casefold() == wanted:
            return "ok"
    return "not_at_work"


def work_gate(enabled: bool, state: str | None, zone_persons: object | None) -> str:
    """Return a reason code.  ``ok`` means person.bryson is in zone.work.

    The person state must be the Work zone name (case-insensitive), and
    ``person.bryson`` must appear in ``zone.work``'s ``persons`` attribute
    (``WORK_ZONE_ID``).  Unknown, unavailable, empty, an unreachable Home
    Assistant read, or an unreadable zone persons list is fail-closed
    (``work_unknown``).  A known state that is not the Work zone, including
    ``home`` and ``not_home``, or a readable zone.work that does not list
    the person, is ``not_at_work``.
    """
    if not enabled:
        return "disabled"
    if state is None:
        return "work_unknown"
    normalized = str(state).strip().casefold()
    if normalized in ("", "unknown", "unavailable", "none"):
        return "work_unknown"
    membership = _in_work_zone(zone_persons)
    if membership == "work_unknown":
        return "work_unknown"
    if normalized in WORK_ZONE_STATES and membership == "ok":
        return "ok"
    return "not_at_work"


def decide(enabled: bool, state: str | None, zone_persons: object | None) -> str:
    """The single reason code for a GDIT notice attempt (0.9.5: no Proton input)."""
    return work_gate(enabled, state, zone_persons)


def job_is_stale(job: dict | None, now: float | None = None) -> bool:
    """True when a GDIT job is older than GDIT_STALE_S (about 15 minutes)."""
    import time

    created = float((job or {}).get("created_at") or 0)
    clock = time.time() if now is None else float(now)
    if created <= 0:
        return True
    return (clock - created) > GDIT_STALE_S


def voicemail_left(row: dict | None) -> bool:
    """True when the call left a recording.

    Uses the same rule as ``notify_render._has_audio`` so phone-agent rows
    (``recording_file`` / ``verbatim_at``, no ``has_audio``) are counted.
    """
    from notify_render import _has_audio

    return _has_audio(row or {})
