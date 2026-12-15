[... earlier output omitted: 290 lines, 15261 characters dropped from the start ...]
    assert ok(mail["subject"], mail["text"], mail["html"]) is True
    # a synopsis, in any old or new form, is refused
    for tail in ("Summary: Wants to confirm pickup.", "Purpose: Wants to confirm pickup.", "Wants to confirm pickup."):
        bad = mail["text"].replace(notify_render.GDIT_NOTE, tail)
        assert ok(mail["subject"], bad, mail["html"]) is False, tail
        assert ok(mail["subject"], bad, mail["html"].replace(notify_render.GDIT_NOTE, tail)) is False, tail
    assert ok(mail["subject"], mail["text"] + " Wants to confirm pickup.", mail["html"]) is False
    assert ok(mail["subject"], mail["text"].replace("Missed call.", "Missed call and voicemail."), mail["html"]) is False
    old = "Missed call\n\nVoicemail left: Yes\n\nTime: Tue Nov 24, 17:15 ET"
    assert ok("Missed call at 17:15 ET", old, mail["html"]) is False
    v096 = mail["text"].replace(notify_render.GDIT_NOTE, "Summary: Wants to confirm pickup.")
    assert ok(mail["subject"], v096, mail["html"]) is False
    assert ok(mail["subject"], mail["text"] + "\n\nextra", mail["html"]) is False
    assert ok("Call from Someone Else at 17:15 ET", mail["text"], mail["html"]) is False


def test_legacy_redacted_payload_is_refused():
    payload = notify_render.gdit_email(_row())
    payload = dict(payload)
    payload["subject"] = "Jordan Hale called at 17:15 ET"
    payload["text"] = "Jordan Hale called at 17:15 ET.\n\nSee Proton for the full message."
    payload["html"] = "<p>See Proton for the full message.</p>"
    assert notify_send.build_gdit_body(payload, notify_send.GDIT_RECIPIENT) is None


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
    body = notify_send.build_gdit_body(payload, notify_send.GDIT_RECIPIENT)
    assert body is not None
    assert body["to"] == [gdit_copy.GDIT_RECIPIENT]
    assert set(body) == {"to", "subject", "text", "html"}
    protonish = dict(payload)
    protonish["category"] = notify_send.CATEGORY
    assert notify_send.build_gdit_body(protonish, notify_send.GDIT_RECIPIENT) is None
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
    assert mod.VERSION == "0.9.7"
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
                assert payload["text"].endswith(notify_render.GDIT_NOTE)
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
    """0.9.7: no email sender, a 403 email, or a held email never stops the work notice."""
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


def test_gdit_has_no_agentmail_path(monkeypatch, tmp_path):
    """0.9.7 (Rule 7): the notice goes only through the Mac mini relay."""
    import inspect

    for gone in ("agentmail_gdit_sender", "build_gdit_agentmail_body", "LABELS_GDIT"):
        assert not hasattr(notify_send, gone), gone
    src = inspect.getsource(_mod(monkeypatch, tmp_path).build_senders)
    gdit_at = src.index('senders["gdit"]')
    block = src[src.rindex("if GDIT_WORK_COPY", 0, gdit_at):]
    assert "gdit_relay.relay_sender" in block
    assert "agentmail" not in block.lower() and "AGENTMAIL" not in block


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

        sender = gdit_relay.relay_sender(lambda: _Dead(), RELAY_CFG, presence_check=presence)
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

    sender = gdit_relay.relay_sender(lambda: _Dead(), RELAY_CFG, presence_check=presence)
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

    sender = gdit_relay.relay_sender(lambda: _Dead(), RELAY_CFG, presence_check=presence)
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

    sender = gdit_relay.relay_sender(lambda: _Dead(), RELAY_CFG, presence_check=presence)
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

    param = inspect.signature(gdit_relay.relay_sender).parameters["presence_check"]
    assert param.default is inspect.Parameter.empty
    assert param.kind is inspect.Parameter.POSITIONAL_OR_KEYWORD


@pytest.mark.asyncio
async def test_missing_presence_check_fails_closed():
    posted = []

    class _Dead:
        def post(self, *args, **kwargs):
            posted.append(True)
            raise AssertionError("must not post without a presence check")

    sender = gdit_relay.relay_sender(lambda: _Dead(), RELAY_CFG, presence_check=None)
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
    assert mail["text"].endswith(notify_render.GDIT_NOTE)
    assert notify_send.gdit_notice_is_clean(mail["subject"], mail["text"], mail["html"]) is True


# ---------------------------------------------------------------- 0.9.7


class _Resp:
    def __init__(self, status):
        self.status = status

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _Session:
    """Records every POST; answers with the given status or raises."""

    def __init__(self, status=200, exc=None):
        self.status, self.exc, self.posts = status, exc, []

    async def close(self):
        return None

    def post(self, url, **kwargs):
        self.posts.append((url, kwargs))
        if self.exc:
            raise self.exc
        return _Resp(self.status)


def _fresh_job(**extra):
    import time

    job = {"id": f"gdit:{REF}", "ref": REF, "created_at": time.time(),
           "payload": notify_render.gdit_email(_row(fields={"reason": "Wants a quote."}))}
    job.update(extra)
    return job


async def _at_work():
    return "Work", IN_ZONE


def test_relay_config_is_https_private_pinned_and_token_protected():
    ok = gdit_relay.Config("https://10.0.0.5:8443", "t" * 40, "AB:" * 31 + "AB")
    assert ok.problem() == "" and ok.url() == "https://10.0.0.5:8443/v1/gdit-notice"
    assert gdit_relay.Config("https://mac-mini.home.arpa", "t" * 40, "ab" * 32).url().endswith(":443/v1/gdit-notice")
    for url in ("", "http://10.0.0.5:8443", "https://relay.example.com", "https://8.8.8.8", "https://user:pw@10.0.0.5",
                "https://10.0.0.5/path", "https://10.0.0.5?x=1", "ftp://10.0.0.5", "https://[::1]:8443", "https://10.0.0.5:99999"):
        assert gdit_relay.Config(url, "t" * 40, "ab" * 32).problem() == "relay-url", url
    assert gdit_relay.Config("https://10.0.0.5", "short", "ab" * 32).problem() == "relay-token"
    assert gdit_relay.Config("https://10.0.0.5", "t" * 40, "nothex").problem() == "relay-pin"
    assert "t" * 40 not in repr(ok) and "10.0.0.5" not in repr(ok)


@pytest.mark.asyncio
async def test_relay_sender_posts_the_pinned_notice_with_token_key_and_cert_pin():
    import aiohttp

    sess = _Session(200)
    send = gdit_relay.relay_sender(lambda: sess, RELAY_CFG, presence_check=_at_work)
    assert await send(_fresh_job()) == (True, "sent", False)
    (url, kw), = sess.posts
    assert url == "https://10.0.0.5:8443/v1/gdit-notice"
    assert kw["headers"]["Authorization"] == "Bearer " + "t" * 40
    assert kw["headers"]["Idempotency-Key"] == f"callcatch-gdit-{REF}"
    assert kw["allow_redirects"] is False
    assert isinstance(kw["ssl"], aiohttp.Fingerprint)
    body = kw["json"]
    assert set(body) == {"ref", "to", "subject", "text", "html"} and body["ref"] == REF
    assert body["to"] == [gdit_copy.GDIT_RECIPIENT]
    assert "Callback: (555) 555-0142" in body["text"]


@pytest.mark.asyncio
@pytest.mark.parametrize("status,retry", [(401, False), (403, False), (404, False), (408, True), (429, True),
                                          (500, True), (503, True)])
async def test_relay_status_codes(status, retry):
    send = gdit_relay.relay_sender(lambda: _Session(status), RELAY_CFG, presence_check=_at_work)
    ok, code, r = await send(_fresh_job())
    assert (ok, r) == (False, retry) and code == f"http-{status}"
    boom = gdit_relay.relay_sender(lambda: _Session(exc=ConnectionError("x")), RELAY_CFG, presence_check=_at_work)
    ok, code, r = await boom(_fresh_job())
    assert (ok, code, r) == (False, "connectionerror", True)


@pytest.mark.asyncio
async def test_relay_not_configured_waits_in_the_queue_and_never_posts():
    sess = _Session(200)
    send = gdit_relay.relay_sender(lambda: sess, gdit_relay.Config("", "", ""), presence_check=_at_work)
    assert await send(_fresh_job()) == (False, "relay-not-configured", True)
    assert sess.posts == []
    # a stale job is dropped for good, configured or not
    assert await send(_fresh_job(created_at=1.0)) == (False, "stale", False)


@pytest.mark.asyncio
async def test_relay_refuses_a_body_that_is_not_the_pinned_clean_notice():
    sess = _Session(200)
    send = gdit_relay.relay_sender(lambda: sess, RELAY_CFG, presence_check=_at_work)
    job = _fresh_job()
    job["payload"] = dict(job["payload"], to=["someone@example.com"])
    assert await send(job) == (False, "blocked-payload", False)
    job = _fresh_job()
    job["payload"] = dict(job["payload"], html=job["payload"]["html"] + "<p>x</p>")
    assert await send(job) == (False, "blocked-payload", False)
    assert sess.posts == []
    other = gdit_relay.relay_sender(lambda: sess, RELAY_CFG, presence_check=_at_work, recipient="someone@example.com")
    assert await other(_fresh_job()) == (False, "blocked-address", False)
    assert sess.posts == []


@pytest.mark.asyncio
async def test_unconfigured_relay_queues_then_drops_after_15_min_with_no_agentmail(monkeypatch, tmp_path):
    import time

    mod = _mod(monkeypatch, tmp_path)  # AgentMail key and inbox ARE configured; the relay is not
    assert mod.GDIT_RELAY.problem() != ""
    async with TestClient(TestServer(mod.make_app())) as client:
        app = client.server.app
        fake = _Session(200)
        mod._box(app)["session"] = fake
        _patch_ha(mod, "off", "Work")
        senders = mod.build_senders(app)
        assert "gdit" in senders
        mod._box(app)["senders"] = senders
        ref = await _finalize(mod, client, "relay-off")
        await mod.agent_tick(app)
        _calls, outbox = mod.ensure_agent(app)
        job = outbox.get(f"gdit:{ref}")
        assert job["status"] == "pending" and job["last_code"] == "relay-not-configured" and job["attempts"] >= 1
        assert job["payload"]  # queued, not lost
        # whatever else was posted, nothing carries the GDIT notice or the pinned address
        for _url, kw in fake.posts:
            assert gdit_copy.GDIT_RECIPIENT not in str(kw.get("json"))
            assert "Callback:" not in str(kw.get("json"))
        # fifteen minutes later the queue drops it, payload cleared
        dropped = mod.expire_stale_gdit(outbox, now=time.time() + 16 * 60)
        assert dropped == [f"gdit:{ref}"]
        assert outbox.get(f"gdit:{ref}")["status"] == "expired"
        assert outbox.get(f"gdit:{ref}")["payload"] == {}
        # and a fresh pending job is not dropped early
        assert mod.expire_stale_gdit(outbox, now=time.time()) == []


def test_relay_options_are_in_the_schema_and_translations():
    root = pathlib.Path(__file__).resolve().parents[1]
    config = (root / "config.yaml").read_text()
    trans = (root / "translations" / "en.yaml").read_text()
    for name in ("gdit_relay_url", "gdit_relay_token", "gdit_relay_tls_sha256"):
        assert f"  {name}:" in config and f"  {name}:" in trans
    assert "gdit_relay_token: password?" in config
    assert 'gdit_work_copy: false' in config
    docs = " ".join((root / "DOCS.md").read_text().split())
    assert "never sends it through AgentMail" in docs and "once in the plain-text part" in docs
    assert gdit_copy.GDIT_RECIPIENT not in docs and gdit_copy.GDIT_RECIPIENT not in (root / "CHANGELOG.md").read_text()


# ---- family: no number anywhere

def test_family_notice_has_no_number_in_any_part_and_is_still_complete():
    mail = notify_render.gdit_email(_row(fields={"caller_name": "Rowan Howe", "reason": "Wants a quote."}))
    assert mail["text"] == ("Call from Family member\n\nCallback: not provided\n\nTime: Tue Nov 24, 17:15 ET"
                            "\n\nVoicemail left: Yes\n\nMissed call. Details are in CallCatch at home.")
    for part in (mail["subject"], mail["text"], mail["html"]):
        assert "555" not in part and "0142" not in part
    assert notify_send.gdit_notice_is_clean(mail["subject"], mail["text"], mail["html"]) is True
    # a named, non-family caller keeps the number, once in each part
    plain = notify_render.gdit_email(_row(fields={"reason": "Wants a quote."}))
    assert plain["text"].count("(555) 555-0142") == 1 and plain["html"].count("(555) 555-0142") == 1


# ---- M-1: stems, number words, non-ASCII, no salvage

@pytest.mark.parametrize("bad", [
    "Wants to talk about alcohol", "Calling about rehab", "about the meds", "needs a Rx refill", "psychiatric visit",
    "asked about ketamine", "TMS appointment", "from the V.A. office", "paid in cash", "late on rent",
    "my therapist called", "pharmacy is ready", "prescribed something", "owes a few thousand", "the landlord called",
    "she is in rehabs", "two medications", "about the divorce", "custody schedule", "counseling session",
    "four one zero five five five", "call back at five five five zero one four two", "nine, one, one, two",
])
def test_m1_stems_and_number_words_send_the_fixed_line(bad):
    assert gdit_redact.safe_purpose(bad) == gdit_redact.FALLBACK_PURPOSE, bad
    assert gdit_redact.purpose_is_safe(bad + ".") is False


@pytest.mark.parametrize("bad", [
    "Wants a quote for the f\u00e9nce", "Ｒehab call", "reh\u200bab call", "al\u00adcohol", "Wants a quote \u0432 today",
    "Wants a quote \u2603",
])
def test_m1_non_ascii_letters_and_hidden_characters_send_the_fixed_line(bad):
    assert gdit_redact.safe_purpose(bad) == gdit_redact.FALLBACK_PURPOSE, bad


def test_m1_normalization_keeps_plain_text_and_curly_quotes():
    assert gdit_redact.normalize("Ｗants\u200b a quote") == "Wants a quote"
    assert gdit_redact.safe_purpose("Wants a quote for the fence \u2014 thanks") != gdit_redact.FALLBACK_PURPOSE
    assert gdit_redact.safe_purpose("It\u2019s about the fence quote") != gdit_redact.FALLBACK_PURPOSE


def test_m1_no_clause_salvage_and_any_unsafe_source_wins():
    assert gdit_redact.safe_purpose("Wants a quote, and a ketamine refill") == gdit_redact.FALLBACK_PURPOSE
    assert gdit_redact.safe_purpose("Wants a quote. Zed said so.") == gdit_redact.FALLBACK_PURPOSE
    # a safe first source does not rescue an unsafe second one (they describe the same call)
    assert gdit_redact.safe_purpose("Wants a quote.", "Also mentioned the meds.") == gdit_redact.FALLBACK_PURPOSE
    assert gdit_redact.safe_purpose("Wants a quote for the fence.") == "Wants a quote for the fence."


# ---- L-1: a hidden caller name must not show in the summary

def test_hidden_name_cannot_reach_the_notice_through_what_the_caller_said():
    gdit_redact.set_private_words("Zed, Rowan, Pinecrest")
    fam = notify_render.gdit_email(_row(fields={"caller_name": "Aunt Marnie Quill", "reason": "Marnie wants to confirm pickup."},
                                        summary="Marnie asked about pickup."))
    assert fam["subject"].startswith("Call from Family member")
    assert "Marnie" not in repr(fam) and "Quill" not in repr(fam) and "pickup" not in repr(fam)
    unk = notify_render.gdit_email(_row(fields={"caller_name": "Dr Smith Office", "reason": "Smith wants a quote."}))
    assert unk["subject"].startswith("Call from unknown caller")
    assert "Smith" not in repr(unk) and "quote" not in repr(unk)


# ---- L-2: no payload on dead jobs

@pytest.mark.asyncio
async def test_l2_dead_gdit_job_payload_is_cleared(tmp_path):
    ob = notify_outbox.Outbox(tmp_path / "ob.json")
    ob.enqueue("gdit", REF, notify_render.gdit_email(_row()))
    ob.enqueue("email", "CC-EM001", {"subject": "keep me"})

    async def dead(job):
        return False, "http-403", False

    await ob.pump_once({"gdit": dead, "email": dead})
    g, e = ob.get(f"gdit:{REF}"), ob.get("email:CC-EM001")
    assert g["status"] == "dead" and g["payload"] == {}
    assert e["status"] == "dead" and e["payload"] == {"subject": "keep me"}  # other kinds are unchanged
    ob.enqueue("gdit", "CC-AB12C", notify_render.gdit_email(_row()))

    async def retry_forever(job):
        return False, "relay-not-configured", True

    base = notify_outbox.now_ts()
    for step in range(notify_outbox.MAX_ATTEMPTS):
        await ob.pump_once({"gdit": retry_forever}, clock=base + (step + 1) * 10**5)
    assert ob.get("gdit:CC-AB12C")["status"] == "dead" and ob.get("gdit:CC-AB12C")["payload"] == {}


def test_l2_scrub_purges_old_closed_payloads_but_not_pending(tmp_path):
    ob = notify_outbox.Outbox(tmp_path / "ob.json")
    payload = notify_render.gdit_email(_row())
    for ref in ("CC-AAAAA", "CC-BBBBB", "CC-CCCCC", "CC-DDDDD"):
        ob.enqueue("gdit", ref, dict(payload))
    data = ob._read()
    data["jobs"]["gdit:CC-AAAAA"]["status"] = "dead"
    data["jobs"]["gdit:CC-BBBBB"]["status"] = "expired"
    data["jobs"]["gdit:CC-CCCCC"]["status"] = "sent"
    ob._write(data)
    assert ob.scrub_closed_gdit() == 3
    assert all(ob.get(f"gdit:{r}")["payload"] == {} for r in ("CC-AAAAA", "CC-BBBBB", "CC-CCCCC"))
    assert ob.get("gdit:CC-DDDDD")["payload"]["subject"].startswith("Call from ")
    assert ob.scrub_closed_gdit() == 0
    raw = (tmp_path / "ob.json").read_text()
    assert raw.count('"payload": {}') == 3  # only the pending job still holds its notice


@pytest.mark.asyncio
async def test_l2_startup_purges_dead_payloads_from_the_outbox_file(monkeypatch, tmp_path, caplog):
    caplog.set_level(logging.INFO)
    mod = _mod(monkeypatch, tmp_path)
    app = mod.make_app()
    _calls, outbox = mod.ensure_agent(app)
    outbox.enqueue("gdit", "CC-DEAD1", notify_render.gdit_email(_row()))
    data = outbox._read()
    data["jobs"]["gdit:CC-DEAD1"]["status"] = "dead"
    outbox._write(data)
    assert outbox.get("gdit:CC-DEAD1")["payload"]
    async with TestClient(TestServer(app)):
        pass
    assert outbox.get("gdit:CC-DEAD1")["payload"] == {}
    assert "gdit scrub payloads n=1" in caplog.text and "Jordan" not in caplog.text


# ---- L-3: the HTML must equal the HTML rebuilt from the parsed fields

def test_l3_html_is_rebuilt_from_the_text_and_must_match():
    mail = notify_render.gdit_email(_row(fields={"reason": "Wants a quote."}))
    subj, text, html = mail["subject"], mail["text"], mail["html"]
    assert notify_send.gdit_notice_is_clean(subj, text, html) is True
    tests = {
        "extra hidden paragraph": html.replace("</div>", '<p style="display:none">more</p></div>'),
        "html comment": html.replace("</body>", "<!-- note --></body>"),
        "changed fixed line": html.replace("Missed call.", "Missed call and voicemail."),
        "added summary": html.replace("</div>", "<p>Summary: Wants a quote.</p></div>"),
        "changed time": html.replace("17:15 ET", "17:16 ET"),
        "style change": html.replace("font-size:16px", "font-size:1px", 1),
        "voicemail flipped": html.replace("Voicemail left: Yes", "Voicemail left: No"),
        "label differs": html.replace("Jordan Hale", "Someone Else"),
    }
    for what, bad in tests.items():
        assert bad != html, what
        assert notify_send.gdit_notice_is_clean(subj, text, bad) is False, what
    # text changed but the html kept: also refused
    assert notify_send.gdit_notice_is_clean(subj, text.replace("Missed call.", "Other."), html) is False
    # TEST prefix round-trips
    t = notify_render.gdit_email(_row(fields={"reason": "Wants a quote."}), test=True)
    assert notify_send.gdit_notice_is_clean(t["subject"], t["text"], t["html"]) is True



# ---------------------------------------------------------------- 0.9.7 (SA L-1, L-2, failure alert, no synopsis)
@pytest.mark.parametrize("host", ["10.0.0.5", "192.168.1.20", "172.16.4.9", "mac-mini.home.arpa", "mac-mini.local"])
def test_l1_relay_host_accepts_private_lan_hosts(host):
    assert gdit_relay.relay_host_allowed(host) is True
    assert gdit_relay.Config(f"https://{host}:8443", "t" * 40, "ab" * 32).problem() == ""


@pytest.mark.parametrize("host", [
    "127.0.0.1", "127.1.2.3", "0.0.0.0", "0.1.2.3", "169.254.1.1", "169.254.169.254", "224.0.0.1", "239.255.255.250",
    "240.0.0.1", "255.255.255.255", "8.8.8.8", "100.64.0.1", "localhost", "relay.example.com", "::1", "fe80::1",
])
def test_l1_relay_host_refuses_loopback_unspecified_link_local_multicast_reserved_and_public(host):
    assert gdit_relay.relay_host_allowed(host) is False
    assert gdit_relay.Config(f"https://{host}", "t" * 40, "ab" * 32).problem() == "relay-url"


@pytest.mark.parametrize("bad", [
    "P.T.S.D. follow up", "P.T.S.D follow up", "his re-hab plan", "re\u2011hab", "a 5k payment", "the 401k", "about 2.5 grand",
    "he got a DUI", "the dui", "she was arrested", "an arrest", "funeral on Friday", "refill the Zoloft", "xanax and adderall",
    "about sertraline", "he died", "passed away", "mushroom therapy", "r.e.h.a.b", "p t s d", "re - hab",
    "p-t-s-d", "KETA-mine", "psych-iatric", "al-co-hol",
])
def test_l2_filter_catches_acronyms_splits_money_drugs_and_events(bad):
    assert gdit_redact.unsafe(bad) is True, bad
    assert gdit_redact.safe_purpose(bad) == gdit_redact.FALLBACK_PURPOSE, bad


@pytest.mark.parametrize("bad", ["P.T.S.D.", "re-hab", "p.t.s.d", "r e h a b", "R.E.H.A.B.", "p-t-s-d", "k.e.t.a.m.i.n.e", "d.u.i."])
def test_l2_squashed_copy_of_the_text_is_also_tested(bad):
    assert gdit_redact.unsafe(bad) is True, bad
    assert gdit_redact.unsafe("hello there " + bad + " and more") is True, bad


@pytest.mark.parametrize("fine", [
    "Wants a quote for the fence.", "Calling about Saturday pickup.", "Individuals and the dining room.",
    "Would like a call back about the 3pm delivery.", "Please confirm the 2 pm slot.", "Asking about the guidelines.",
    "Wondering about the delivery schedule.",
])
def test_l2_common_words_are_not_over_blocked(fine):
    assert gdit_redact.unsafe(fine) is False, fine
    assert gdit_redact.safe_purpose(fine) == fine


@pytest.mark.asyncio
async def test_gdit_notice_payload_carries_no_transcript_summary_or_reason(monkeypatch, tmp_path):
    """CoS D-A: through the real finalize path, nothing the caller said is in the queued GDIT job."""
    import hashlib

    mod = _mod(monkeypatch, tmp_path)
    seen = []
    async with TestClient(TestServer(mod.make_app())) as client:
        app = client.server.app

        async def fake(job):
            if job["kind"] == "gdit":
                seen.append(repr(job["payload"]))
            return True, "sent", False

        _patch_ha(mod, "off", "Work")
        mod._box(app)["senders"] = {"push": fake, "email": fake, "gdit": fake}
        resp = await client.post("/api/agent/call", json={
            "op": "final", "call_key": hashlib.sha256(b"d-a").hexdigest()[:32], "kind": "message", "caller_hint": CALLER,
            "fields": {"caller_name": "Jordan Hale", "reason": "ZEBRAQUOKKA fence quote"},
            "transcript": "Caller: MARIGOLDVALE hi this is Jordan Hale about the fence quote and my doctor."},
            headers={"Authorization": f"Bearer {AGENT}"})
        assert resp.status == 200
        await mod.agent_tick(app)
        assert len(seen) == 1
        blob = seen[0]
        for banned in ("ZEBRAQUOKKA", "MARIGOLDVALE", "fence", "quote", "doctor", "Summary", "ranscript"):
            assert banned not in blob, banned
        assert notify_render.GDIT_NOTE in blob and "(555) 555-0142" in blob and "Call from " in blob


@pytest.mark.asyncio
async def test_failed_gdit_notice_raises_one_piifree_notification_and_success_clears_it(monkeypatch, tmp_path):
    mod = _mod(monkeypatch, tmp_path)
    calls = []

    async def fake_service(session, domain, service, data=None, **kw):
        calls.append((domain, service, dict(data or {})))
        return 200, {}

    monkeypatch.setattr(mod, "ha_call_service", fake_service)
    async with TestClient(TestServer(mod.make_app())) as client:
        app = client.server.app
        mod._box(app)["session"] = _Session(200)
        await mod.gdit_failure_alert(app, REF, "relay-pin-mismatch")
        await mod.gdit_failure_alert(app, "not a ref", "Relay Not Configured!!")
        assert [c[:2] for c in calls] == [("persistent_notification", "create")] * 2
        first, second = calls[0][2], calls[1][2]
        assert first["notification_id"] == second["notification_id"] == mod.GDIT_ALERT_ID  # replaced, never stacked
        assert REF in first["message"] and "relay-pin-mismatch" in first["message"]
        assert "a call" in second["message"] and "relaynotconfigured" in second["message"]
        blob = repr(calls)
        for banned in ("555", "Jordan", "10.0.0.5", gdit_copy.GDIT_RECIPIENT, "http", "token"):
            assert banned not in blob, banned
        # leaving work or aging out is not a fault
        calls.clear()
        await mod.gdit_failure_alert(app, REF, "not_at_work")
        await mod.gdit_failure_alert(app, REF, "stale")
        assert calls == []
        await mod.gdit_failure_clear(app)
        assert calls == [("persistent_notification", "dismiss", {"notification_id": mod.GDIT_ALERT_ID})]


@pytest.mark.asyncio
async def test_dead_and_expired_gdit_jobs_raise_the_alert_and_a_send_dismisses_it(monkeypatch, tmp_path):

    mod = _mod(monkeypatch, tmp_path)
    calls = []

    async def fake_service(session, domain, service, data=None, **kw):
        calls.append((service, (data or {}).get("notification_id"), (data or {}).get("message", "")))
        return 200, {}

    monkeypatch.setattr(mod, "ha_call_service", fake_service)
    async with TestClient(TestServer(mod.make_app())) as client:
        app = client.server.app
        mod._box(app)["session"] = _Session(200)
        _patch_ha(mod, "off", "Work")

        async def pin_mismatch(job):
            return False, "relay-pin", False  # refused, not retryable -> dead

        async def ok(job):
            return True, "sent", False

        mod._box(app)["senders"] = {"push": ok, "email": ok, "gdit": pin_mismatch}
        ref = await _finalize(mod, client, "dead-alert")
        await mod.agent_tick(app)
        _calls, outbox = mod.ensure_agent(app)
        assert outbox.get(f"gdit:{ref}")["status"] == "dead"
        creates = [c for c in calls if c[0] == "create" and c[1] == mod.GDIT_ALERT_ID]
        assert creates and ref in creates[-1][2] and "relay-pin" in creates[-1][2]
        assert "Jordan" not in repr(calls) and "555" not in repr(calls)
        # a later notice that does send dismisses it
        mod._box(app)["senders"] = {"push": ok, "email": ok, "gdit": ok}
        calls.clear()
        await _finalize(mod, client, "dead-alert-2")
        await mod.agent_tick(app)
        assert ("dismiss", mod.GDIT_ALERT_ID, "") in calls
