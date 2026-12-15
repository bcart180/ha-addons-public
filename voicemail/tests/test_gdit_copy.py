"""GDIT work notice (0.8.8, 0.9.5): zone gate, callback number, redacted synopsis, pins, independent of Proton.

Fake data only: 555-01xx numbers and invented names.
"""
from __future__ import annotations

import logging
import pathlib
import sys

import pytest
from aiohttp.test_utils import TestClient, TestServer

from test_trust import _load

ROOT = pathlib.Path(__file__).resolve().parents[1] / "rootfs" / "app"
sys.path.insert(0, str(ROOT))

import call_summary  # noqa: E402
import gdit_copy  # noqa: E402
import gdit_redact  # noqa: E402


@pytest.fixture(autouse=True)
def _private_words():
    """Synthetic private deny-list (the real one lives in the add-on option, never in the repo)."""
    gdit_redact.set_private_words("Zed, Anaya, Rowan, Pinecrest")
    yield
    gdit_redact.set_private_words("")
import notify_outbox  # noqa: E402
import notify_render  # noqa: E402
import notify_send  # noqa: E402

AGENT = "agent-token-555-" + "x" * 24
TS = 1_795_558_500  # 2026-11-24 17:15:00 America/New_York
REF = "CC-G0T01"
CALLER = "+15555550142"
IN_ZONE = [gdit_copy.WORK_PERSON]


def _row(**extra) -> dict:
    row = {
        "ref": REF,
        "created_at": TS,
        "duration_s": 42,
        "hung_up_early": False,
        "has_audio": True,
        "summary": "Jordan asked if Saturday afternoon still works for pickup.",
        "transcript": "Caller: Hi, this is Jordan Hale.  Can I come by after 3?",
        "fields": {
            "caller_name": "Jordan Hale",
            "caller_name_source": "contact",
            "caller_id": CALLER,
            "callback_number": CALLER,
        },
        "notes": [],
    }
    fields = dict(row["fields"])
    if "fields" in extra:
        fields.update(extra.pop("fields"))
    row.update(extra)
    row["fields"] = fields
    return row


def test_work_gate_only_work_zone():
    assert gdit_copy.work_gate(False, "Work", IN_ZONE) == "disabled"
    assert gdit_copy.work_gate(True, "Work", IN_ZONE) == "ok"
    assert gdit_copy.work_gate(True, "work", IN_ZONE) == "ok"
    assert gdit_copy.work_gate(True, "WORK", IN_ZONE) == "ok"
    assert gdit_copy.work_gate(True, "home", IN_ZONE) == "not_at_work"
    assert gdit_copy.work_gate(True, "not_home", []) == "not_at_work"
    assert gdit_copy.work_gate(True, "on", []) == "not_at_work"
    for state in (None, "unknown", "unavailable", "", "none"):
        assert gdit_copy.work_gate(True, state, IN_ZONE) == "work_unknown", state


def test_work_gate_requires_zone_work_persons():
    assert gdit_copy.WORK_ZONE_ID == "zone.work"
    # A second zone also named Work: person state matches, but zone.work is empty.
    assert gdit_copy.work_gate(True, "Work", []) == "not_at_work"
    assert gdit_copy.work_gate(True, "Work", ["person.other"]) == "not_at_work"
    assert gdit_copy.work_gate(True, "Work", None) == "work_unknown"
    assert gdit_copy.work_gate(True, "Work", "person.bryson") == "work_unknown"
    assert gdit_copy.work_gate(True, "Work", {"persons": IN_ZONE}) == "work_unknown"
    # Entity id match is case-insensitive.
    assert gdit_copy.work_gate(True, "Work", ["Person.Bryson"]) == "ok"


def test_decide_is_the_work_gate_only():
    assert gdit_copy.decide(False, "Work", IN_ZONE) == "disabled"
    assert gdit_copy.decide(True, None, IN_ZONE) == "work_unknown"
    assert gdit_copy.decide(True, "unavailable", IN_ZONE) == "work_unknown"
    assert gdit_copy.decide(True, "home", []) == "not_at_work"
    assert gdit_copy.decide(True, "Work", None) == "work_unknown"
    assert gdit_copy.decide(True, "Work", []) == "not_at_work"
    assert gdit_copy.decide(True, "Work", IN_ZONE) == "ok"
    assert not hasattr(gdit_copy, "no_proton")
    assert "no_proton" not in gdit_copy.REASONS


def test_voicemail_left_uses_has_audio_rule_for_agent_rows():
    agent = {
        "ref": REF,
        "created_at": TS,
        "recording_file": "CC-G0T01.wav",
        "verbatim_at": TS,
    }
    assert "has_audio" not in agent
    assert notify_render._has_audio(agent) is True
    assert gdit_copy.voicemail_left(agent) is True
    assert notify_render.voicemail_left_label(agent) == "Yes"
    mail = notify_render.gdit_email(agent)
    assert "Voicemail left: Yes" in mail["text"]
    assert "Voicemail left: Yes" in mail["html"]
    assert notify_send.gdit_notice_is_clean(mail["subject"], mail["text"], mail["html"]) is True

    quiet = {"ref": REF, "created_at": TS, "recording_file": "", "verbatim_at": 0}
    assert notify_render._has_audio(quiet) is False
    assert gdit_copy.voicemail_left(quiet) is False
    assert "Voicemail left: No" in notify_render.gdit_email(quiet)["text"]

    assert gdit_copy.voicemail_left({"ref": REF, "verbatim_at": TS}) is True
    assert gdit_copy.voicemail_left({"ref": REF, "recording_file": "CC-G0T01.wav"}) is True
    assert gdit_copy.voicemail_left({"ref": REF, "has_audio": True}) is True
    assert gdit_copy.voicemail_left({"ref": REF, "has_audio": False}) is False
    assert gdit_copy.voicemail_left({}) is False
    assert gdit_copy.voicemail_left(None) is False


def test_notice_has_name_callback_time_voicemail_and_synopsis_only():
    mail = notify_render.gdit_email(_row(fields={"reason": "Wants to confirm pickup for Saturday afternoon."}))
    assert mail["subject"] == "Call from Jordan Hale at 17:15 ET"
    assert mail["text"] == ("Call from Jordan Hale\n\nCallback: (555) 555-0142\n\nTime: Tue Nov 24, 17:15 ET"
                            "\n\nVoicemail left: Yes\n\nSummary: Wants to confirm pickup for Saturday afternoon.")
    assert "Callback: (555) 555-0142" in mail["html"] and "Summary: Wants to confirm" in mail["html"]
    assert "Time: Tue Nov 24, 17:15 ET" in mail["html"]
    blob = mail["subject"] + mail["text"] + mail["html"]
    assert "5550142" not in blob and "+1555" not in blob  # only the formatted number, once per body
    assert mail["subject"].count("555") == 0  # the subject never carries the number
    assert "transcript" not in blob.lower()
    assert "http" not in blob.lower() and "href=" not in blob.lower() and "tel:" not in blob.lower()
    assert "proton" not in blob.lower()
    assert "@" not in mail["text"] and "@" not in mail["html"]
    assert notify_send.gdit_notice_is_clean(mail["subject"], mail["text"], mail["html"]) is True
    empty = notify_render.gdit_email(_row(has_audio=False, transcript="", summary="", fields={"reason": ""}))
    assert "Voicemail left: No" in empty["text"]
    assert "Summary: Personal call; details withheld." in empty["text"]
    assert notify_send.gdit_notice_is_clean(empty["subject"], empty["text"], empty["html"]) is True


def test_callback_number_formats_and_falls_back():
    assert call_summary.full_number_display("+15555550142") == "(555) 555-0142"
    assert call_summary.full_number_display("555-555-0143") == "(555) 555-0143"
    assert call_summary.full_number_display("(555) 555-0144") == "(555) 555-0144"
    assert call_summary.full_number_display("", "+15555550145") == "(555) 555-0145"  # falls through to caller id
    for bad in ("", None, "(•••) •••-0142", "0142", "anonymous", "+1555555", "+14155550142"[:-1] + "x", "+10005550142", "+15551550142"):
        assert call_summary.full_number_display(bad) == "", bad
    # A masked or missing number reads "not provided"; the notice still goes out.
    row = _row(fields={"caller_id": "", "callback_number": "", "reason": "Wants a callback."})
    mail = notify_render.gdit_email(row)
    assert "Callback: not provided" in mail["text"]
    assert notify_send.gdit_notice_is_clean(mail["subject"], mail["text"], mail["html"]) is True


def test_unknown_name_label_is_unknown_caller_and_number_has_its_own_line():
    row = _row(fields={"caller_name": "", "caller_name_source": "", "reason": "Wants a quote."})
    mail = notify_render.gdit_email(row)
    assert mail["subject"] == "Call from unknown caller at 17:15 ET"
    assert "Callback: (555) 555-0142" in mail["text"]
    assert "number ending" not in mail["text"]


def test_family_caller_reads_family_member_and_name_appears_nowhere():
    for name, reason, summary in (
        ("Rowan Howe", "Wants a quote.", ""),
        ("rowan", "Rowan wants to confirm pickup on Saturday.", "Rowan asked about pickup."),
        ("Mom", "Wants a callback.", ""),
    ):
        mail = notify_render.gdit_email(_row(fields={"caller_name": name, "reason": reason}, summary=summary))
        blob = mail["subject"] + mail["text"] + mail["html"]
        assert "rowan" not in blob.lower() and "mom" not in blob.lower(), name
        assert mail["subject"] == "Call from Family member at 17:15 ET", name
        assert mail["text"].startswith("Call from Family member\n\nCallback: (555) 555-0142\n\nTime: Tue Nov 24, 17:15 ET")
        assert "Voicemail left: Yes" in mail["text"] and "Summary: " in mail["text"]
        assert "Call from Family member" in mail["html"]
        assert notify_send.gdit_notice_is_clean(mail["subject"], mail["text"], mail["html"]) is True
    # The family name in the summary is dropped, not shown.
    mail = notify_render.gdit_email(_row(fields={"caller_name": "Rowan", "reason": "Rowan wants to confirm pickup on Saturday."}, summary=""))
    assert "Rowan" not in mail["text"]
    # A withheld name that is not family stays "unknown caller".
    other = notify_render.gdit_email(_row(fields={"caller_name": "Dr Smith Office", "reason": "Wants a quote."}))
    assert other["subject"] == "Call from unknown caller at 17:15 ET"
    # While the private list is not loaded nobody is identified as family (fail closed).
    gdit_redact.set_private_words("")
    assert gdit_redact.is_family_caller("Rowan Howe") is False


def test_synopsis_is_capped_at_160_and_cut_at_a_word():
    long = " ".join(["Wants to talk through the schedule for the delivery next week"] * 6)
    out = gdit_redact.safe_purpose(long)
    assert len(out) <= gdit_redact.PURPOSE_MAX == 160
    assert out.endswith(".") and "  " not in out
    assert not out[:-1].endswith(("Wan", "sched", "deliv"))  # no half word
    mail = notify_render.gdit_email(_row(fields={"reason": long}))
    summary = mail["text"].split("Summary: ", 1)[1]
    assert 0 < len(summary) <= 160
    assert notify_send.gdit_notice_is_clean(mail["subject"], mail["text"], mail["html"]) is True
    # A body whose summary is 161 characters is refused by the sender check.
    over = mail["text"].split("Summary: ", 1)[0] + "Summary: " + "a" * 160 + "b"
    assert notify_send.gdit_notice_is_clean(mail["subject"], over, mail["html"]) is False


def test_sender_check_pins_the_callback_line():
    mail = notify_render.gdit_email(_row(fields={"reason": "Wants a quote."}))
    def ok(text, html=None):
        return notify_send.gdit_notice_is_clean(mail["subject"], text, html or mail["html"])

    assert ok(mail["text"]) is True
    assert ok(mail["text"].replace("(555) 555-0142", "5555550142")) is False  # wrong format
    assert ok(mail["text"].replace("(555) 555-0142", "(155) 555-0142")) is False  # not NANP
    assert ok(mail["text"].replace("Callback: (555) 555-0142\n\n", "")) is False  # line missing
    assert ok(mail["text"].replace("(555) 555-0142", "(555) 555-0199")) is False  # html disagrees
    assert ok(mail["text"], mail["html"].replace("(555) 555-0142", "(555) 555-0142 (555) 555-0142")) is False
    assert ok(mail["text"], mail["html"] + '<a href="https://x.example">x</a>') is False
    assert ok(mail["text"] + "\n\nFull transcript: Caller: hi") is False


def test_redaction_removes_family_health_va_address_money_and_government_text():
    sample = _row(fields={"caller_name": "Pat Testcaller",
                          "reason": "Calling about the fence quote.  Zed has a doctor appointment at 12 Pinecrest Way."},
                  summary="")
    mail = notify_render.gdit_email(sample, test=True)
    assert mail["subject"] == "TEST: Call from Pat Testcaller at 17:15 ET"
    assert "Summary: Calling about the fence quote." in mail["text"]
    blob = (mail["subject"] + mail["text"] + mail["html"]).lower()
    for banned in ("zed", "doctor", "appointment", "12 ", "pinecrest", "address"):
        assert banned not in blob
    assert notify_send.gdit_notice_is_clean(mail["subject"], mail["text"], mail["html"]) is True
    # Nothing safe left: the fixed fallback line.
    all_bad = notify_render.gdit_email(_row(fields={"reason": "Zed's doctor appointment at 12 Pinecrest Way"}, summary=""))
    assert "Summary: Personal call; details withheld." in all_bad["text"]
    for bad in ("Anaya has a school form", "Rowan called about the VA claim", "wire the money to my account",
                "about the SCIF badge", "my home address is on the card", "call 410-555-0142 about it"):
        assert gdit_redact.safe_purpose(bad) == gdit_redact.FALLBACK_PURPOSE, bad
    # A family or medical name is never used as the label.
    assert gdit_redact.safe_label("Rowan Howe", CALLER) == "number ending 0142"
    assert gdit_redact.safe_label("Dr Smith Office", CALLER) == "number ending 0142"
    assert gdit_redact.safe_label("", "") == "unknown caller"


def test_sender_rechecks_redaction_and_pins_shape():
    mail = notify_render.gdit_email(_row(fields={"reason": "Wants to confirm pickup."}))
    bad_text = mail["text"].replace("Wants to confirm pickup.", "Zed has a doctor appointment.")
    assert notify_send.gdit_notice_is_clean(mail["subject"], bad_text, mail["html"]) is False
    old = "Missed call\n\nVoicemail left: Yes\n\nTime: Tue Nov 24, 17:15 ET"
    assert notify_send.gdit_notice_is_clean("Missed call at 17:15 ET", old, mail["html"]) is False
    v094 = ("Call from Jordan Hale\n\nVoicemail left: Yes\n\nTime: Tue Nov 24, 17:15 ET\n\n"
            "Purpose: Wants to confirm pickup.")
    assert notify_send.gdit_notice_is_clean(mail["subject"], v094, mail["html"]) is False
    assert notify_send.gdit_notice_is_clean(mail["subject"], mail["text"] + "\n\nextra", mail["html"]) is False
    assert notify_send.gdit_notice_is_clean("Call from Someone Else at 17:15 ET", mail["text"], mail["html"]) is False


def test_legacy_redacted_payload_is_refused():
    payload = notify_render.gdit_email(_row())
    payload = dict(payload)
    payload["subject"] = "Jordan Hale called at 17:15 ET"
    payload["text"] = "Jordan Hale called at 17:15 ET.\n\nSee Proton for the full message."
    payload["html"] = "<p>See Proton for the full message.</p>"
    assert notify_send.build_gdit_agentmail_body(payload, notify_send.GDIT_RECIPIENT) is None


def test_proton_pin_unchanged_and_refuses_gdit():
    assert notify_send.parse_recipient("callcatch-test@proton.me") == "callcatch-test@proton.me"
    assert notify_send.parse_recipient("callcatch-test@protonmail.com") == "callcatch-test@protonmail.com"
    assert notify_send.parse_recipient(gdit_copy.GDIT_RECIPIENT) == ""
    assert notify_send.sender_allowed("callcatch-notices@agentmail.to") is True


def test_gdit_pin_is_exact_address_and_domain():
    pin = gdit_copy.GDIT_RECIPIENT
    local, _, domain = pin.partition("@")
    assert not hasattr(notify_send, "GDIT_DOMAINS")
    assert notify_send.GDIT_RECIPIENT is pin
    assert notify_send.parse_gdit_recipient(pin) == pin
    assert notify_send.parse_gdit_recipient(pin.upper()) == pin
    assert notify_send.parse_gdit_recipient(pin.swapcase()) == pin
    for bad in (
        f"other@{domain}",
        f"{local}@mail.{domain}",
        pin + ".example",
        f"{local}@proton.me",
        pin + f",other@{domain}",
        "someone@gmail.com",
        "",
    ):
        assert notify_send.parse_gdit_recipient(bad) == "", bad
        assert notify_send.gdit_recipient_allowed(bad) is False


def test_mail_to_schema_stays_proton_only():
    config = (pathlib.Path(__file__).resolve().parents[1] / "config.yaml").read_text()
    assert "mail_to: match(^[A-Za-z0-9._+\\-]{1,64}@(proton\\.me|protonmail\\.com)$)?" in config
    assert "gdit_work_copy: false" in config
    assert "gdit_work_copy: bool" in config


def test_gdit_body_and_idempotency_are_distinct():
    payload = notify_render.gdit_email(_row())
    body = notify_send.build_gdit_agentmail_body(payload, notify_send.GDIT_RECIPIENT)
    assert body is not None
    assert body["to"] == [gdit_copy.GDIT_RECIPIENT]
    assert body["labels"] == ["callcatch", "callcatch_gdit_notice"]
    protonish = dict(payload)
    protonish["category"] = notify_send.CATEGORY
    assert notify_send.build_gdit_agentmail_body(protonish, notify_send.GDIT_RECIPIENT) is None
    job = {"id": f"gdit:{REF}", "ref": REF}
    assert notify_send.idempotency_key({"id": f"email:{REF}", "ref": REF}) == f"callcatch-{REF}"
    assert notify_send.gdit_idempotency_key(job) == f"callcatch-gdit-{REF}"
    assert notify_send.idempotency_key(job) != notify_send.gdit_idempotency_key(job)


def _mod(monkeypatch, tmp_path, **extra):
    return _load(
        monkeypatch,
        tmp_path,
        agent_token=AGENT,
        push_service="mobile_app_test_phone",
        mail_backend="agentmail",
        mail_to="callcatch-test@proton.me",
        agentmail_inbox="callcatch-test@agentmail.to",
        agentmail_api_key="am-key-555-not-real",
        gdit_work_copy=True,
        **extra,
    )


async def _finalize(mod, client, label="gdit"):
    import hashlib

    key = hashlib.sha256(label.encode()).hexdigest()[:32]
    resp = await client.post(
        "/api/agent/call",
        json={
            "op": "final",
            "call_key": key,
            "kind": "message",
            "caller_hint": CALLER,
            "fields": {"caller_name": "Jordan Hale", "reason": "pickup"},
            "transcript": "Caller: Hi, this is Jordan Hale.",
        },
        headers={"Authorization": f"Bearer {AGENT}"},
    )
    body = await resp.json()
    assert resp.status == 200, body
    return body["ref"]


def _patch_ha(mod, dry_run: str, presence: str | None, zone_persons=...):
    if zone_persons is ...:
        if presence is not None and str(presence).strip().casefold() in gdit_copy.WORK_ZONE_STATES:
            zone_persons = list(IN_ZONE)
        elif presence in (None, "", "unknown", "unavailable", "none"):
            zone_persons = None
        else:
            zone_persons = []

    async def read_state(_app, entity):
        if entity == "input_boolean.callcatch_notify_dry_run":
            return dry_run
        if entity == gdit_copy.WORK_PERSON:
            return presence
        return None

    async def read_persons(_app, entity_id):
        if entity_id != gdit_copy.WORK_ZONE_ID:
            return None
        return zone_persons

    mod.read_entity_state = read_state
    mod.read_zone_persons = read_persons


@pytest.mark.asyncio
async def test_option_default_off_is_quiet_disabled(monkeypatch, tmp_path, caplog):
    caplog.set_level(logging.INFO)
    mod = _load(
        monkeypatch,
        tmp_path,
        agent_token=AGENT,
        push_service="mobile_app_test_phone",
        mail_to="callcatch-test@proton.me",
        agentmail_inbox="callcatch-test@agentmail.to",
    )
    assert mod.GDIT_WORK_COPY is False
    assert mod.VERSION == "0.9.5"
    async with TestClient(TestServer(mod.make_app())) as client:
        app = client.server.app
        sent = []

        async def fake(job):
            sent.append(job["id"])
            return True, "sent", False

        _patch_ha(mod, "off", "Work")
        mod._box(app)["senders"] = {"push": fake, "email": fake, "gdit": fake}
        await _finalize(mod, client, "default-off")
        await mod.agent_tick(app)
        assert any(i.startswith("email:") for i in sent)
        assert not any(i.startswith("gdit:") for i in sent)
        assert "gdit" not in caplog.text


@pytest.mark.asyncio
async def test_dry_run_logs_would_send_only(monkeypatch, tmp_path, caplog):
    caplog.set_level(logging.INFO)
    mod = _mod(monkeypatch, tmp_path)
    async with TestClient(TestServer(mod.make_app())) as client:
        app = client.server.app
        sent = []

        async def fake(job):
            sent.append(job["id"])
            return True, "sent", False

        _patch_ha(mod, "on", "Work")
        mod._box(app)["senders"] = {"push": fake, "email": fake, "gdit": fake}
        ref = await _finalize(mod, client, "dry")
        await mod.agent_tick(app)
        _calls, outbox = mod.ensure_agent(app)
        assert sent == []
        assert outbox.get(f"email:{ref}")["status"] == "dry_run"
        assert outbox.get(f"gdit:{ref}")["status"] == "dry_run"
        assert outbox.get(f"gdit:{ref}")["payload"] == {}
        assert "gdit would-send reason=dry_run" in caplog.text
        assert "Jordan" not in caplog.text
        assert "555" not in caplog.text
        assert "gdit.com" not in caplog.text


@pytest.mark.asyncio
async def test_finalized_call_enqueues_and_sends_gdit_at_work(monkeypatch, tmp_path, caplog):
    caplog.set_level(logging.INFO)
    mod = _mod(monkeypatch, tmp_path)
    async with TestClient(TestServer(mod.make_app())) as client:
        app = client.server.app
        sent = []

        async def fake(job):
            sent.append(job["id"])
            if job["kind"] == "gdit":
                payload = job["payload"]
                assert payload["to"] == [gdit_copy.GDIT_RECIPIENT]
                assert payload["subject"].startswith("Call from ") and payload["subject"].endswith(" ET")
                assert "Voicemail left:" in payload["text"]
                assert "Summary:" in payload["text"]
                assert "Callback: (555) 555-0142" in payload["text"]
                assert "http" not in payload.get("html", "").lower()
            return True, "sent", False

        _patch_ha(mod, "off", "Work")
        mod._box(app)["senders"] = {"push": fake, "email": fake, "gdit": fake}
        ref = await _finalize(mod, client, "send")
        await mod.agent_tick(app)
        _calls, outbox = mod.ensure_agent(app)
        assert f"email:{ref}" in sent
        assert f"gdit:{ref}" in sent
        assert outbox.get(f"gdit:{ref}")["status"] == "sent"
        assert "gdit sent reason=sent" in caplog.text
        assert "Jordan" not in caplog.text
        assert "555-0142" not in caplog.text and "5550142" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "presence,reason",
    [
        ("home", "not_at_work"),
        ("not_home", "not_at_work"),
        ("unknown", "work_unknown"),
        ("unavailable", "work_unknown"),
        (None, "work_unknown"),
        ("", "work_unknown"),
    ],
)
async def test_presence_fail_closed_skips_notice(monkeypatch, tmp_path, caplog, presence, reason):
    caplog.set_level(logging.INFO)
    mod = _mod(monkeypatch, tmp_path)
    async with TestClient(TestServer(mod.make_app())) as client:
        app = client.server.app
        sent = []

        async def fake(job):
            sent.append(job["id"])
            return True, "sent", False

        _patch_ha(mod, "off", presence)
        mod._box(app)["senders"] = {"push": fake, "email": fake, "gdit": fake}
        ref = await _finalize(mod, client, f"work-{presence}")
        await mod.agent_tick(app)
        _calls, outbox = mod.ensure_agent(app)
        assert f"email:{ref}" in sent
        assert f"gdit:{ref}" not in sent
        assert outbox.get(f"gdit:{ref}") is None
        assert f"gdit skip reason={reason}" in caplog.text
        assert "Jordan" not in caplog.text


@pytest.mark.asyncio
async def test_gdit_is_independent_of_the_proton_email(monkeypatch, tmp_path, caplog):
    """0.9.5: no email sender, a 403 email, or a held email never stops the work notice."""
    caplog.set_level(logging.INFO)
    for label, senders_for in (
        ("no-email-sender", lambda fake, dead: {"push": fake, "gdit": fake}),
        ("email-403", lambda fake, dead: {"push": fake, "email": dead, "gdit": fake}),
    ):
        (tmp_path / label).mkdir()
        mod = _mod(monkeypatch, tmp_path / label)
        async with TestClient(TestServer(mod.make_app())) as client:
            app = client.server.app
            sent = []

            async def fake(job):
                sent.append(job["id"])
                return True, "sent", False

            async def dead(job):
                sent.append(job["id"])
                return False, "403", False

            _patch_ha(mod, "off", "Work")
            mod._box(app)["senders"] = senders_for(fake, dead)
            ref = await _finalize(mod, client, label)
            await mod.agent_tick(app)
            _calls, outbox = mod.ensure_agent(app)
            assert outbox.get(f"email:{ref}")["status"] != "sent"
            assert f"gdit:{ref}" in sent, label
            assert outbox.get(f"gdit:{ref}")["status"] == "sent", label
            assert "Jordan" not in caplog.text


@pytest.mark.asyncio
async def test_gdit_is_not_sent_when_away_even_if_proton_sent(monkeypatch, tmp_path):
    mod = _mod(monkeypatch, tmp_path)
    async with TestClient(TestServer(mod.make_app())) as client:
        app = client.server.app
        sent = []

        async def fake(job):
            sent.append(job["id"])
            return True, "sent", False

        _patch_ha(mod, "off", "home")
        mod._box(app)["senders"] = {"push": fake, "email": fake, "gdit": fake}
        ref = await _finalize(mod, client, "away")
        await mod.agent_tick(app)
        assert f"email:{ref}" in sent and f"gdit:{ref}" not in sent


def test_gdit_sender_is_built_without_the_proton_route(monkeypatch, tmp_path):
    """The work notice keeps its AgentMail sender when the Proton route is not AgentMail."""
    import inspect

    src = inspect.getsource(_mod(monkeypatch, tmp_path).build_senders)
    gdit_at = src.index('senders["gdit"]')
    assert src.rindex("if GDIT_WORK_COPY", 0, gdit_at) > src.rindex("mail_ready()", 0, gdit_at)
    assert "sender_allowed(AGENTMAIL_INBOX)" in src


def test_outbox_accepts_gdit_kind():
    assert "gdit" in notify_outbox.KINDS
    assert notify_outbox.ID_RE.fullmatch("gdit:CC-AB12C")
    assert not notify_outbox.ID_RE.fullmatch("email:CC-EXAMPLE")


def test_stale_gdit_job_is_refused_and_not_retried():
    now = 1_800_000_000
    fresh = {"created_at": now - 60}
    stale = {"created_at": now - (15 * 60 + 1)}
    missing = {}
    assert gdit_copy.job_is_stale(fresh, now=now) is False
    assert gdit_copy.job_is_stale(stale, now=now) is True
    assert gdit_copy.job_is_stale(missing, now=now) is True


@pytest.mark.asyncio
async def test_stale_gdit_sender_does_not_send():
    posted = []

    class _Dead:
        def post(self, *args, **kwargs):
            posted.append(True)
            raise AssertionError("stale job must not be posted")

    async def send_job():
        async def presence():
            return "Work", IN_ZONE

        sender = notify_send.agentmail_gdit_sender(
            lambda: _Dead(), "callcatch-test@agentmail.to", "am-key-555-not-real",
            presence_check=presence,
        )
        job = {
            "id": f"gdit:{REF}",
            "ref": REF,
            "created_at": 1.0,
            "payload": notify_render.gdit_email(_row()),
        }
        return await sender(job)

    ok, code, retry = await send_job()
    assert (ok, code, retry) == (False, "stale", False)
    assert posted == []


@pytest.mark.asyncio
async def test_send_time_presence_recheck_fails_closed():
    posted = []

    class _Dead:
        def post(self, *args, **kwargs):
            posted.append(True)
            raise AssertionError("must not post when no longer at work")

    async def presence():
        return "home", []

    sender = notify_send.agentmail_gdit_sender(
        lambda: _Dead(), "callcatch-test@agentmail.to", "am-key-555-not-real",
        presence_check=presence,
    )
    import time
    job = {
        "id": f"gdit:{REF}",
        "ref": REF,
        "created_at": time.time(),
        "payload": notify_render.gdit_email(_row()),
    }
    ok, code, retry = await sender(job)
    assert (ok, code, retry) == (False, "not_at_work", False)
    assert posted == []


@pytest.mark.asyncio
async def test_send_time_requires_zone_work_membership():
    posted = []

    class _Dead:
        def post(self, *args, **kwargs):
            posted.append(True)
            raise AssertionError("must not post when zone.work persons is empty")

    async def presence():
        return "Work", []

    sender = notify_send.agentmail_gdit_sender(
        lambda: _Dead(), "callcatch-test@agentmail.to", "am-key-555-not-real",
        presence_check=presence,
    )
    import time
    job = {
        "id": f"gdit:{REF}",
        "ref": REF,
        "created_at": time.time(),
        "payload": notify_render.gdit_email(_row()),
    }
    ok, code, retry = await sender(job)
    assert (ok, code, retry) == (False, "not_at_work", False)
    assert posted == []


@pytest.mark.asyncio
async def test_send_time_zone_read_failure_is_work_unknown():
    posted = []

    class _Dead:
        def post(self, *args, **kwargs):
            posted.append(True)
            raise AssertionError("must not post when zone.work cannot be read")

    async def presence():
        return "Work", None

    sender = notify_send.agentmail_gdit_sender(
        lambda: _Dead(), "callcatch-test@agentmail.to", "am-key-555-not-real",
        presence_check=presence,
    )
    import time
    job = {
        "id": f"gdit:{REF}",
        "ref": REF,
        "created_at": time.time(),
        "payload": notify_render.gdit_email(_row()),
    }
    ok, code, retry = await sender(job)
    assert (ok, code, retry) == (False, "work_unknown", False)
    assert posted == []


def test_presence_check_is_required():
    import inspect

    param = inspect.signature(notify_send.agentmail_gdit_sender).parameters["presence_check"]
    assert param.default is inspect.Parameter.empty
    assert param.kind is inspect.Parameter.POSITIONAL_OR_KEYWORD


@pytest.mark.asyncio
async def test_missing_presence_check_fails_closed():
    posted = []

    class _Dead:
        def post(self, *args, **kwargs):
            posted.append(True)
            raise AssertionError("must not post without a presence check")

    sender = notify_send.agentmail_gdit_sender(
        lambda: _Dead(), "callcatch-test@agentmail.to", "am-key-555-not-real",
        presence_check=None,
    )
    import time
    job = {
        "id": f"gdit:{REF}",
        "ref": REF,
        "created_at": time.time(),
        "payload": notify_render.gdit_email(_row()),
    }
    ok, code, retry = await sender(job)
    assert (ok, code, retry) == (False, "work_unknown", False)
    assert posted == []


@pytest.mark.asyncio
async def test_presence_fail_closed_when_work_state_but_not_in_zone_work(
        monkeypatch, tmp_path, caplog):
    caplog.set_level(logging.INFO)
    mod = _mod(monkeypatch, tmp_path)
    async with TestClient(TestServer(mod.make_app())) as client:
        app = client.server.app
        sent = []

        async def fake(job):
            sent.append(job["id"])
            return True, "sent", False

        _patch_ha(mod, "off", "Work", zone_persons=[])
        mod._box(app)["senders"] = {"push": fake, "email": fake, "gdit": fake}
        ref = await _finalize(mod, client, "other-work-zone")
        await mod.agent_tick(app)
        _calls, outbox = mod.ensure_agent(app)
        assert f"email:{ref}" in sent
        assert f"gdit:{ref}" not in sent
        assert outbox.get(f"gdit:{ref}") is None
        assert "gdit skip reason=not_at_work" in caplog.text


def test_startup_clears_pending_gdit_when_option_is_off(monkeypatch, tmp_path):
    mod = _load(
        monkeypatch,
        tmp_path,
        agent_token=AGENT,
        mail_to="callcatch-test@proton.me",
        agentmail_inbox="callcatch-test@agentmail.to",
    )
    assert mod.GDIT_WORK_COPY is False
    app = mod.make_app()
    _calls, outbox = mod.ensure_agent(app)
    payload = notify_render.gdit_email(_row())
    outbox.enqueue("gdit", "CC-AB12C", payload)
    outbox.enqueue("email", "CC-AB12C", {"subject": "keep"})
    assert mod.clear_pending_gdit_if_disabled(app) == 1
    assert outbox.get("gdit:CC-AB12C")["status"] == "expired"
    assert outbox.get("email:CC-AB12C")["status"] == "pending"
    assert outbox.get("gdit:CC-AB12C")["payload"] == {}


def test_startup_leaves_pending_gdit_when_option_is_on(monkeypatch, tmp_path):
    mod = _mod(monkeypatch, tmp_path)
    app = mod.make_app()
    _calls, outbox = mod.ensure_agent(app)
    outbox.enqueue("gdit", "CC-AB12C", notify_render.gdit_email(_row()))
    assert mod.clear_pending_gdit_if_disabled(app) == 0
    assert outbox.get("gdit:CC-AB12C")["status"] == "pending"


def test_docs_and_changelog_omit_the_work_address():
    root = pathlib.Path(__file__).resolve().parents[1]
    docs = (root / "DOCS.md").read_text(encoding="utf-8")
    changelog = (root / "CHANGELOG.md").read_text(encoding="utf-8")
    assert gdit_copy.GDIT_RECIPIENT not in docs
    assert gdit_copy.GDIT_RECIPIENT not in changelog
    assert "gdit.com" not in docs
    assert "gdit.com" not in changelog


def test_unconfigured_private_list_fails_closed_to_number_label_and_fallback():
    gdit_redact.set_private_words("")
    assert gdit_redact.configured() is False
    assert gdit_redact.safe_purpose("Calling about the fence quote.") == gdit_redact.FALLBACK_PURPOSE
    assert gdit_redact.safe_label("Jordan Hale", CALLER) == "number ending 0142"
    mail = notify_render.gdit_email(_row())
    assert mail["subject"].startswith("Call from unknown caller at ")
    assert "Callback: (555) 555-0142" in mail["text"]
    assert "Summary: Personal call; details withheld." in mail["text"]
    assert notify_send.gdit_notice_is_clean(mail["subject"], mail["text"], mail["html"]) is True
