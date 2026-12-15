[... earlier output omitted: 2066 lines, 81995 characters dropped from the start ...]
    raw = bytes(buf)
    try:
        body = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    return body if isinstance(body, dict) else None


def agent_item(row: dict) -> dict:
    """CallCatch inbox row for a phone-agent call.  Fields were cleaned already."""
    f = row.get("fields") or {}
    ref = str(row.get("ref") or "")
    notes = list(row.get("notes") or [])
    transcript = str(row.get("transcript") or "") or agent_calls.turns_text(row)
    if row.get("summary"):
        transcript = f"Summary: {row['summary']}" + (f"\n{transcript}" if transcript else "")
    if not transcript:
        parts = []
        if f.get("reason"):
            parts.append(f"Reason: {f['reason']}")
        parts += [f"Note: {n}" for n in notes]
        transcript = "\n".join(parts)
    caller = f.get("caller_id") or f.get("callback_number") or ""
    item = inbox_store.item_from_payload(
        {
            "voicemail_id": "pa-" + ref.lower(),
            "call_id": "pa-" + ref.lower(),
            "from": caller,
            "caller_title": f.get("caller_name") or "",
            "transcript_text": transcript,
            "duration_sec": int(row.get("duration_s") or 0),
            "date": agent_calls.iso(float(row.get("created_at") or 0)),
            "summary": {
                "name": f.get("caller_name") or "",
                "reason": f.get("reason") or "",
                "callback": f.get("callback_number") or "",
                "urgency": f.get("urgency") or "normal",
            },
        }
    )
    item["source"] = "phone_agent"
    # Summary comes from the agent's structured fields only.  item_from_payload
    # would derive one from the transcript when reason is blank, and that
    # transcript is caller turn text (audit L2).
    item["summary"] = call_summary.stored_or_extract(
        {"source": "phone_agent", "summary": {
            "name": f.get("caller_name") or "",
            "reason": f.get("reason") or "",
            "callback": f.get("callback_number") or "",
            "urgency": f.get("urgency") if f.get("urgency") in call_summary.URGENCY else "normal",
        }}
    )
    item["agent_ref"] = ref
    item["hung_up_early"] = bool(row.get("hung_up_early"))
    item["agent_notes"] = notes
    if row.get("recording_file"):
        item["has_audio"] = True
        item["recording_name"] = row["recording_file"]
    item["recording_verbatim"] = bool(row.get("verbatim_at"))
    if row.get("conversation_id"):
        item["agent_conversation_id"] = row["conversation_id"]
    return item


def _timeout_quota(app: web.Application) -> bool:
    """L7: at most TIMEOUT_NOTIFY_PER_DAY hung-up-early notices per ET day."""
    box = _box(app)
    day = datetime.now(ZoneInfo("America/New_York")).date().isoformat()
    used = box.get("timeout_notices")
    if not used or used[0] != day:
        used = (day, 0)
    if used[1] >= TIMEOUT_NOTIFY_PER_DAY:
        box["timeout_notices"] = used
        return False
    box["timeout_notices"] = (day, used[1] + 1)
    return True


async def read_entity_payload(app: web.Application, entity_id: str) -> dict | None:
    """One HA state payload through the Supervisor.  None when unavailable."""
    session = _box(app).get("session")
    if not _in_ha() or session is None:
        return None
    hdr = {"Authorization": f"Bearer {_supervisor_token()}"}
    try:
        async with session.get(f"http://supervisor/core/api/states/{entity_id}", headers=hdr,
                               timeout=ClientTimeout(total=5)) as resp:
            if resp.status != 200:
                return None
            body = await resp.json()
    except Exception as exc:  # noqa: BLE001
        log.warning("state %s error: %s", entity_id, type(exc).__name__)
        return None
    return body if isinstance(body, dict) else None


async def read_entity_state(app: web.Application, entity_id: str) -> str | None:
    """One HA state read through the Supervisor.  None when unavailable."""
    body = await read_entity_payload(app, entity_id)
    if body is None:
        return None
    return str(body.get("state", "")).lower()


async def read_zone_persons(app: web.Application, entity_id: str) -> list[str] | None:
    """Return a zone's persons attribute, or None when the read fails."""
    body = await read_entity_payload(app, entity_id)
    if body is None:
        return None
    attrs = body.get("attributes")
    if not isinstance(attrs, dict) or "persons" not in attrs:
        return None
    persons = attrs.get("persons")
    if not isinstance(persons, (list, tuple)):
        return None
    return [str(p) for p in persons]


async def read_work_presence(app: web.Application) -> tuple[str | None, list[str] | None]:
    """person.bryson state and zone.work persons.  None means the read failed."""
    state = await read_entity_state(app, gdit_copy.WORK_PERSON)
    persons = await read_zone_persons(app, gdit_copy.WORK_ZONE_ID)
    return state, persons


NOTIFY_HOLD_MAX_S = 6 * 3600


async def notify_gate(app: web.Application) -> str:
    """M5 / N2: input_boolean.callcatch_notify_dry_run gates email + push.

    "send" only on an explicit "off".  "dry_run" only on an explicit "on"
    (pending jobs close without sending).  Anything else (missing, unavailable,
    unknown, unreadable, an HA restart) is "hold": nothing is sent and jobs stay
    pending, so a call during an HA blip still notifies once the switch reads off.
    Held jobs older than NOTIFY_HOLD_MAX_S close as "expired" (no stale backlog)."""
    state = await read_entity_state(app, NOTIFY_DRY_RUN_ENTITY)
    if state == "off":
        return "send"
    if state == "on":
        return "dry_run"
    return "hold"


async def notify_dry_run(app: web.Application) -> bool:
    """True unless email + push would actually send now (gate is "send")."""
    return (await notify_gate(app)) != "send"



def apply_caller_identity(app: web.Application, row: dict) -> None:
    """Set fields.caller_name from the private directory, then CNAM, then a usable spoken name.

    Names and numbers are never logged here.
    """
    if not isinstance(row, dict):
        return
    f = row.setdefault("fields", {})
    if not isinstance(f, dict):
        row["fields"] = {}
        f = row["fields"]
    number = f.get("caller_id") or f.get("callback_number") or ""
    existing = f.get("caller_name") or ""
    cnam = f.get("cnam") or row.get("cnam") or ""
    try:
        directory = ensure_contacts(app).directory.loaded()
    except Exception:  # noqa: BLE001 - a directory read must not block the notice
        directory = {}
    orgs: dict = {}
    try:
        orgs = ensure_contacts(app).directory.loaded_orgs()
    except Exception:  # noqa: BLE001
        orgs = {}
    org = contacts_sync.lookup_org(number, orgs)
    if org:
        f["org"] = org
    name, source = contacts_sync.lookup_display(number, directory, cnam)
    if not name and contacts_sync.name_is_usable(existing):
        name, source = contacts_sync.clean_name(existing), "spoken"
    if name:
        f["caller_name"] = name
        f["caller_name_source"] = source
    else:
        f["caller_name_source"] = source or "none"
        if not contacts_sync.name_is_usable(existing):
            f["caller_name"] = ""


async def deliver_final(app: web.Application, row: dict) -> None:
    """First finalization of a call: store, queue callback, enqueue email + push once."""
    store = ensure_runtime(app)
    _calls, outbox = ensure_agent(app)
    ref = str(row.get("ref") or "")
    f = row.get("fields") or {}
    if not (row.get("transcript") or row.get("notes") or row.get("turns") or row.get("summary")
            or row.get("capture_failed") or any(
        f.get(k) for k in ("caller_name", "reason", "caller_id", "callback_number")
    )):
        # Nothing at all was captured (no caller id either): not a real call.
        _log_safe(f"agent final ref={ref} empty, not notified")
        return
    if not row.get("capture_failed") and not agent_calls.AgentCalls.has_speech(row):
        # Bryson's rule (2026-12-11): no transcript means no ping, no alert, and no
        # row in CallCatch or Home Assistant.  A caller id alone is not a message.
        _calls.set_dropped(ref, True)
        _log_safe(f"agent final ref={ref} no transcript, not stored, not notified")
        return
    apply_caller_identity(app, row)
    _calls.patch_fields(ref, row.get("fields") or {})
    item = agent_item(row)
    saved = store.upsert(item, preserve_heard=True)
    if (row.get("fields") or {}).get("callback_requested"):
        # Queued in the panel.  No callcatch_callback_requested event here:
        # the outbox push below is the one owner of the phone-agent notice (L3).
        store.request_callback(saved["voicemail_id"], actor="agent")
    if row.get("final_source") == "timeout" and not _timeout_quota(app):
        await _after_change(app)
        _log_safe(f"agent final ref={ref} timeout cap reached, saved without notice")
        return
    created_at = agent_calls.iso(float(row.get("created_at") or 0))
    mail = notify_render.email(row, [MAIL_TO] if MAIL_TO else [], MAIL_FROM, include_number=EMAIL_FULL_NUMBER,
                                panel_base_url=PANEL_BASE_URL)
    mail["created_at"] = created_at
    outbox.enqueue("email", ref, mail)
    outbox.enqueue("push", ref, notify_render.push(
        row, badge=reminders.badge_count(store.list_items()), quiet=call_summary.quiet_active()))
    await follow_gdit(app, row)
    await _after_change(app)
    _log_safe(
        f"agent final ref={ref} source={row.get('final_source')} early={'yes' if row.get('hung_up_early') else 'no'} "
        f"from={call_summary.mask_number((row.get('fields') or {}).get('caller_id') or '') or 'none'}"
    )


async def deliver_late(app: web.Application, row: dict) -> None:
    """Content after the email went out: update the stored row only, plus at
    most one masked "details added" push.  The email is never sent twice."""
    store = ensure_runtime(app)
    _calls, outbox = ensure_agent(app)
    apply_caller_identity(app, row)
    store.upsert(agent_item(row), preserve_heard=True)
    if LATE_UPDATE_PUSH:
        outbox.enqueue("push_update", str(row.get("ref") or ""), notify_render.push(row, update=True))
    await _after_change(app)
    _log_safe(f"agent late update ref={row.get('ref')}")


async def api_agent_call(request: web.Request) -> web.Response:
    denied = deny_agent(request)
    if denied:
        return denied
    body = await _agent_json(request)
    if body is None:
        return web.json_response({"ok": False, "error": "bad-request"}, status=400)
    op = str(body.get("op") or "")
    key = str(body.get("call_key") or "")
    if op not in ("touch", "final", "ended") or not _KEY_RE.fullmatch(key):
        return web.json_response({"ok": False, "error": "bad-request"}, status=400)
    calls, _outbox = ensure_agent(request.app)
    hint = str(body.get("caller_hint") or "")
    conv = agent_calls.clean_conversation_id(body.get("conversation_id"))
    start = agent_calls.clean_call_start(body.get("call_start"))
    # Match a call already holding this conversation id, else this caller ID +
    # platform call start; the Line call key is the fallback.
    if conv:
        found = calls.find_by_conversation(conv)  # a conversation id is authoritative
    else:
        found = calls.find_by_start(hint, start) if (start and hint) else ""
    if not found and hint:
        found = calls.find_telnyx_caller(hint, start)
    if not found and not hint and not conv:
        # 0.8.11: caller-less tool calls of one call share one row (one notice per call).
        found = calls.find_orphan_open()
    key = found or key
    try:
        if op == "touch":
            res = calls.touch(key, body.get("fields"), hint, turn=body.get("turn"),
                              summary=body.get("summary"), conversation_id=conv, call_start=start)
            if res["late"] and res["changed"]:
                await deliver_late(request.app, res["row"])
        elif op == "final":
            res = calls.agent_final(
                key, str(body.get("kind") or ""), body.get("fields"), hint,
                hook_expected=HOOK_EXPECTED, hook_grace_s=HOOK_GRACE_S,
                summary=body.get("summary"), conversation_id=conv, call_start=start,
                recording_hold=CAPTURE_ON, recording_grace_s=RECORDING_GRACE_S,
            )
            if res["notify"]:
                await deliver_final(request.app, res["row"])
            elif res["late"] and res["changed"]:
                await deliver_late(request.app, res["row"])
        else:
            res = calls.ended(key, hook_expected=HOOK_EXPECTED, hook_grace_s=HOOK_GRACE_S,
                              recording_hold=CAPTURE_ON, recording_grace_s=RECORDING_GRACE_S)
            if res.get("row") is None:
                return web.json_response({"ok": True, "state": "unknown"})
            if res["notify"]:
                await deliver_final(request.app, res["row"])
    except ValueError:
        return web.json_response({"ok": False, "error": "bad-request"}, status=400)
    row = res["row"]
    return web.json_response({"ok": True, "ref": row["ref"], "state": row["state"]})


async def api_agent_hook(request: web.Request) -> web.Response:
    denied = deny_agent(request)
    if denied:
        return denied
    body = await _agent_json(request)
    if body is None:
        return web.json_response({"ok": False, "error": "bad-request"}, status=400)
    calls, _outbox = ensure_agent(request.app)
    key = str(body.get("call_key") or "")
    hint = str(body.get("caller_hint") or "")
    if not _KEY_RE.fullmatch(key):
        # No per-call key on the hook: match the newest open call from that number.
        key = calls.find_open_by_caller(hint) or str(body.get("fallback_key") or "")
    if not _KEY_RE.fullmatch(key):
        return web.json_response({"ok": False, "error": "bad-request"}, status=400)
    try:
        res = calls.hook(key, str(body.get("hook_id") or ""), body.get("transcript"), hint,
                         recording_hold=CAPTURE_ON, recording_grace_s=RECORDING_GRACE_S)
    except ValueError:
        return web.json_response({"ok": False, "error": "bad-request"}, status=400)
    if res["notify"]:
        await deliver_final(request.app, res["row"])
    elif res["late"] and res["changed"] and not res["duplicate"]:
        await deliver_late(request.app, res["row"])
    row = res["row"]
    return web.json_response({"ok": True, "ref": row["ref"], "state": row["state"], "duplicate": res["duplicate"]})


async def ha_calendar_events(session: ClientSession | None, entity: str, start_iso: str, end_iso: str) -> list | None:
    if not _in_ha() or session is None or not freebusy.CAL_RE.fullmatch(entity):
        return None
    url = f"http://supervisor/core/api/calendars/{entity}"
    hdr = {"Authorization": f"Bearer {_supervisor_token()}"}
    try:
        async with session.get(url, headers=hdr, params={"start": start_iso, "end": end_iso},
                               timeout=ClientTimeout(total=15)) as resp:
            if resp.status != 200:
                log.warning("calendar read HTTP %s", resp.status)
                return None
            data = await resp.json(content_type=None)
    except Exception as exc:  # noqa: BLE001
        log.warning("calendar read %s", type(exc).__name__)
        return None
    return data if isinstance(data, list) else None


async def api_agent_freebusy(request: web.Request) -> web.Response:
    denied = deny_agent(request)
    if denied:
        return denied
    from datetime import datetime as _dt, timedelta as _td

    today = _dt.now(freebusy.TZ).date()
    checked = freebusy.validate_range(request.query.get("start_date"), request.query.get("days"), today)
    if isinstance(checked, str):
        return web.json_response({"ok": False, "error": checked}, status=400)
    start, days = checked
    cache = _box(request.app).setdefault("fb_cache", {})
    ckey = f"{start.isoformat()}:{days}"
    hit = cache.get(ckey)
    loop_now = asyncio.get_running_loop().time()
    if hit and loop_now - hit[0] < 60:
        return web.json_response({"ok": True, **hit[1]})
    lo = _dt.combine(start, _dt.min.time(), freebusy.TZ)
    hi = lo + _td(days=days)
    events: list = []
    session = _box(request.app).get("session")
    for entity in FREEBUSY_CALENDARS:
        got = await ha_calendar_events(session, entity, lo.isoformat(), hi.isoformat())
        if got is None:
            return web.json_response({"ok": False, "error": "calendar-unavailable"}, status=503)
        events.extend(got)
    blocks = freebusy.busy_blocks(events, start, days, FREEBUSY_WINDOW)
    out = freebusy.response(blocks, start, days, FREEBUSY_WINDOW)
    cache.clear()
    cache[ckey] = (loop_now, out)
    return web.json_response({"ok": True, **out})


def ensure_capture(app: web.Application) -> telnyx_capture.Capture:
    box = _box(app)
    cap = box.get("capture")
    if cap is None:
        cap = telnyx_capture.Capture(data_dir(), allowed_connections=TELNYX_CONNECTION_IDS)
        cap.on_delete_failed = lambda info: telnyx_delete_alert(app, info)
        cap.on_delete_recovered = lambda info: telnyx_delete_recovered(app, info)
        box["capture"] = cap
    return cap


DELETE_ALERT_EVENT = "callcatch_telnyx_delete_failed"
DELETE_ALERT_ID = "callcatch_telnyx_delete_failed"


def _delete_alert_id(recording_id: str) -> str:
    stem = re.sub(r"[^a-z0-9]", "", str(recording_id or "").lower())[:8] or "unknown"
    return f"{DELETE_ALERT_ID}_{stem}"


async def telnyx_delete_alert(app: web.Application, info: dict) -> None:
    """A failed Telnyx delete is loud (0.8.12): HA persistent notification + event.

    One notification per recording (same id is replaced, not stacked).  No
    caller number, name or transcript: only a short recording id prefix, the
    error code, the attempt count and whether CallCatch will retry."""
    rid = str((info or {}).get("recording_id") or "")
    code = re.sub(r"[^a-z0-9_-]", "", str((info or {}).get("code") or "delete").lower())[:40] or "delete"
    tries = int((info or {}).get("tries") or 0)
    terminal = bool((info or {}).get("terminal"))
    short = re.sub(r"[^a-z0-9]", "", rid.lower())[:8] or "unknown"
    nxt = ("CallCatch gave up.  The recording is still stored at Telnyx and must be removed by hand."
           if terminal else "CallCatch will retry automatically.")
    message = (f"CallCatch could not delete Telnyx recording {short} (code {code}, attempt {tries}).  "
               f"{nxt}  Check the CallCatch log.")
    session = _box(app).get("session")
    if session is None:
        log.error("recording telnyx-delete alert no-session rec=%s", short)
        return
    status, _ = await ha_call_service(session, "persistent_notification", "create", {
        "notification_id": _delete_alert_id(rid),
        "title": "CallCatch: Telnyx recording delete failed",
        "message": message,
    })
    if not 200 <= int(status) < 300:
        log.error("recording telnyx-delete alert notify http %s rec=%s", status, short)
    await ha_fire_event(session, DELETE_ALERT_EVENT,
                        {"recording": short, "code": code, "tries": tries, "terminal": terminal})


async def telnyx_delete_recovered(app: web.Application, info: dict) -> None:
    """A later retry deleted it: clear that recording's notification."""
    session = _box(app).get("session")
    if session is None:
        return
    await ha_call_service(session, "persistent_notification", "dismiss",
                          {"notification_id": _delete_alert_id(str((info or {}).get("recording_id") or ""))})


async def drop_capture(app: web.Application, job: dict) -> bool:
    """Bryson's rule (2026-12-11): no transcript means no ping, no alert, no row, nothing in HA."""
    calls, _outbox = ensure_agent(app)
    dropped = calls.drop_capture(_capture_info(job))
    if dropped:
        log.info("recording no-speech dropped: not stored, not notified")
    return dropped


def _capture_info(job: dict) -> dict:
    return {
        "recording_id": job.get("recording_id") or "",
        "session": job.get("call_session_id") or "",
        "leg": job.get("call_leg_id") or "",
        "control": job.get("call_control_id") or "",
        "caller": job.get("from") or "",
        "cnam": job.get("cnam") or "",
        "start_ts": job.get("start_ts") or 0,
        "end_ts": job.get("end_ts") or 0,
        "duration_s": job.get("duration_s") or 0,
        "transcript": job.get("transcript") or "",
        "file": job.get("file") or "",
        "failed": bool(job.get("failed")),
        "error_code": job.get("error_code") or "",
        "siblings_open": bool(job.get("siblings_open")),
    }


async def attach_capture(app: web.Application, job: dict) -> str:
    """One recording joins one call row and enqueues the one notice."""
    calls, _outbox = ensure_agent(app)
    res = calls.apply_capture(_capture_info(job))
    row = res.get("row")
    if not row:
        return ""
    if res.get("notify"):
        await deliver_final(app, row)
    elif res.get("late") and res.get("changed") and row.get("dropped_no_transcript"):
        # The caller-id-only row was never stored or notified; this is its first real content.
        calls.set_dropped(str(row.get("ref") or ""), False)
        row.pop("dropped_no_transcript", None)
        await deliver_final(app, row)
    elif res.get("late") and res.get("changed"):
        await deliver_late(app, row)
    return str(row.get("ref") or "")


def _http_net(app: web.Application) -> telnyx_capture.HttpNet:
    return telnyx_capture.HttpNet(
        _box(app).get("session"), TELNYX_API_KEY, XAI_API_KEY, XAI_STT_MODEL, delete_remote=TELNYX_DELETE,
    )


async def capture_tick(app: web.Application, net: Any = None, force: bool = False) -> list[str]:
    """Poll Telnyx when due, then advance every saved recording.  Tests pass ``net``."""
    if not force and os.environ.get("VM_CAPTURE_AUTO", "1") != "1":
        return []
    cap = ensure_capture(app)
    box = _box(app)
    use = net if net is not None else box.get("capture_net")
    if use is None:
        if not CAPTURE_ON:
            return []
        use = _http_net(app)
    codes: list[str] = []
    loop_now = asyncio.get_running_loop().time()
    if CAPTURE_ON and TELNYX_API_KEY and getattr(use, "list_recordings", None) and loop_now - float(box.get("capture_poll_at") or 0) >= TELNYX_POLL_S:
        box["capture_poll_at"] = loop_now
        codes.append(await cap.poll(use))
    try:
        delete_gate = await notify_gate(app)
    except Exception:  # noqa: BLE001
        delete_gate = "hold"
    codes.extend(await cap.advance(use, lambda job: attach_capture(app, job), delete_gate=delete_gate,
                                   drop=lambda job: drop_capture(app, job)))
    if loop_now - float(box.get("capture_sweep_at") or 0) >= 3600:
        box["capture_sweep_at"] = loop_now
        cap.sweep_retention()
    return codes


async def api_agent_telnyx(request: web.Request) -> web.Response:
    """Reduced Telnyx event from CallCatch Line.  Line already checked the signature."""
    denied = deny_agent(request)
    if denied:
        return denied
    body = await _agent_json(request)
    if body is None or not isinstance(body.get("event"), dict):
        return web.json_response({"ok": False, "error": "bad-request"}, status=400)
    result = ensure_capture(request.app).ingest_webhook(body["event"])
    if os.environ.get("VM_CAPTURE_AUTO", "1") == "1":
        task = asyncio.create_task(_capture_safe(request.app))
        _box(request.app)["capture_task"] = task
    return web.json_response({"ok": bool(result.get("ok")), "duplicate": bool(result.get("duplicate")),
                              "ignored": bool(result.get("ignored"))})


async def _capture_safe(app: web.Application) -> None:
    try:
        await capture_tick(app)
    except Exception as exc:  # noqa: BLE001
        log.warning("recording tick %s", type(exc).__name__)


async def follow_gdit(app: web.Application, row: dict) -> str:
    """0.9.5: when a call is finalized, maybe enqueue the GDIT work notice.

    Independent of the Proton email: a failed, blocked or held Proton send does
    not stop it, and it does not wait for it.  Logs a reason code only; names,
    numbers and the work address are never logged.  When gdit_work_copy is off
    this is a quiet no-op (reason disabled).  The presence gate is person.bryson
    in zone.work (person state and that zone's persons attribute), fail-closed,
    and the sender checks it again at send time.  The notify dry-run switch
    still applies: with it on, the queued job closes as dry_run and is not sent.
    """
    if not GDIT_WORK_COPY:
        return "disabled"
    state, zone_persons = await read_work_presence(app)
    reason = gdit_copy.decide(True, state, zone_persons)
    if reason != "ok":
        log.info("gdit skip reason=%s", reason)
        return reason
    ref = str((row or {}).get("ref") or "")
    _calls, outbox = ensure_agent(app)
    outbox.enqueue("gdit", ref, notify_render.gdit_email(row or {}))
    log.info("gdit enqueue reason=ok")
    return "ok"


async def email_failed_alert(app: web.Application, rec: dict) -> None:
    """A transcript email that will not be retried is loud (0.8.12).

    HA persistent notification only: the CallCatch ref and a short code.  No
    caller, number, transcript, host or address.  One per ref (replaced)."""
    ref = str((rec or {}).get("ref") or "")
    ref = ref if notify_send.REF_RE.fullmatch(ref) else ""
    code = re.sub(r"[^a-z0-9_-]", "", str((rec or {}).get("last_code") or "failed").lower())[:40] or "failed"
    log.error("notify email FAILED (not retried) ref=%s code=%s", ref or "none", code)
    session = _box(app).get("session")
    if session is None:
        return
    try:
        status, _ = await ha_call_service(session, "persistent_notification", "create", {
            "notification_id": f"callcatch_email_failed_{(ref or 'unknown').lower().replace('-', '_')}",
            "title": "CallCatch: transcript email failed",
            "message": (f"The transcript email for {ref or 'a call'} could not be sent (code {code}) and will "
                        f"not be retried.  The call is still in the CallCatch panel."),
        })
        if not 200 <= int(status) < 300:
            log.error("notify email alert http %s", status)
    except Exception as exc:  # noqa: BLE001 - the error log above already fired
        log.error("notify email alert %s", type(exc).__name__)


GDIT_ALERT_ID = "callcatch_gdit_notice_failed"


async def gdit_failure_alert(app: web.Application, ref: str, code: str) -> None:
    """0.9.7: a GDIT notice that did not go out (relay down, pin mismatch, refused, dropped) is visible.

    One HA persistent notification, replaced by the latest failure.  Only the CallCatch ref and a short
    code: no caller, number, summary, host, token or address.  Cleared by the next successful send."""
    ref = ref if notify_send.REF_RE.fullmatch(ref or "") else "a call"
    code = re.sub(r"[^a-z0-9_-]", "", str(code or "not-sent").lower())[:40] or "not-sent"
    if code in ("not_at_work", "stale"):
        log.info("gdit notice closed code=%s", code)  # he left work, or it aged out: not a fault
        return
    log.warning("gdit notice failed code=%s", code)
    session = _box(app).get("session")
    if session is None:
        return
    try:
        await ha_call_service(session, "persistent_notification", "create", {
            "notification_id": GDIT_ALERT_ID,
            "title": "CallCatch: work notice not sent",
            "message": (f"The GDIT work notice for {ref} was not sent (code {code}).  It will not be retried.  "
                        f"The call is in the CallCatch panel.  Check the Mac mini relay if this repeats."),
        })
    except Exception as exc:  # noqa: BLE001 - the warning above already fired
        log.warning("gdit alert %s", type(exc).__name__)


async def gdit_failure_clear(app: web.Application) -> None:
    session = _box(app).get("session")
    if session is None:
        return
    try:
        await ha_call_service(session, "persistent_notification", "dismiss", {"notification_id": GDIT_ALERT_ID})
    except Exception as exc:  # noqa: BLE001
        log.warning("gdit alert clear %s", type(exc).__name__)


def expire_stale_gdit(outbox: "notify_outbox.Outbox", now: float | None = None) -> list[str]:
    """Close pending GDIT jobs older than the stale window, whatever the gate or relay state.

    A queued notice that could not go out (relay not configured, switch held) is dropped, not
    kept for later; the payload is cleared.  Silent: no push, no expiry count."""
    clock = notify_outbox.now_ts() if now is None else now
    return outbox.suppress_pending(status="expired", created_before=clock - gdit_copy.GDIT_STALE_S,
                                   kinds=("gdit",))


async def agent_tick(app: web.Application) -> None:
    calls, outbox = ensure_agent(app)
    for jid in expire_stale_gdit(outbox):
        log.info("gdit drop reason=stale")
        job = outbox.get(jid) or {}
        await gdit_failure_alert(app, str(job.get("ref") or ""), str(job.get("last_code") or "") or "not-sent")
    for row in calls.sweep(AGENT_INACTIVITY_S, HOOK_EXPECTED, HOOK_GRACE_S,
                           recording_hold=CAPTURE_ON, recording_grace_s=RECORDING_GRACE_S):
        await deliver_final(app, row)
    box = _box(app)
    senders = box.get("senders")
    if senders is None:
        senders = build_senders(app)
        box["senders"] = senders
    gate = await notify_gate(app)
    if box.get("notify_gate") != gate:
        log.info("notify gate %s (%s)", gate, NOTIFY_DRY_RUN_ENTITY)  # once per change
        box["notify_gate"] = gate
    if gate == "dry_run":
        for jid in outbox.suppress_pending():
            log.info("dry_run on: would send %s (not sent)", jid)
            if jid.startswith("gdit:"):
                log.info("gdit would-send reason=dry_run")
        return
    if gate == "hold":
        expired = outbox.suppress_pending(status="expired",
                                          created_before=notify_outbox.now_ts() - NOTIFY_HOLD_MAX_S)
        for jid in expired:
            log.info("held too long, not sent: %s", jid)
        if expired:
            # R3-L1: one masked push waits behind the same gate, and the sensor shows the count.
            outbox.note_expired(len(expired))
            box["sensor_dirty"] = True
        return
    for rec in await outbox.pump_once(senders):
        if rec.get("kind") == "gdit" and rec.get("status") == "sent":
            log.info("gdit sent reason=sent")
            await gdit_failure_clear(app)
        elif rec.get("status") != "sent":
            log.warning("notify %s attempt=%s code=%s status=%s", rec.get("kind"), rec.get("attempts"),
                        rec.get("last_code"), rec.get("status"))
            if rec.get("kind") == "email" and rec.get("status") == "dead":
                await email_failed_alert(app, rec)
            if rec.get("kind") == "gdit" and rec.get("status") == "dead":
                await gdit_failure_alert(app, str(rec.get("ref") or ""), str(rec.get("last_code") or ""))


async def index(_request: web.Request) -> web.Response:
    return web.FileResponse(STATIC / "index.html")


async def background(app: web.Application) -> None:
    delay = 2
    try:
        while True:
            try:
                box = _box(app)
                if box.get("sensor_dirty"):
                    ok = await publish_now(app)
                    if ok:
                        box["sensor_dirty"] = False
                        delay = 2
                    else:
                        delay = min(delay * 2, 60)
                queue = box.get("drive_queue")
                if queue is not None:
                    await queue.pump_once()
                loop_now = asyncio.get_running_loop().time()
                if loop_now - float(box.get("agent_tick_at") or 0) >= 10:
                    box["agent_tick_at"] = loop_now
                    if AGENT_TOKEN:
                        await agent_tick(app)
                    if CAPTURE_ON:
                        await capture_tick(app)
                await sensor_self_heal(app)
                if AGENT_TOKEN:
                    await reminder_tick(app)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                log.warning("background %s", type(exc).__name__)
            await asyncio.sleep(delay if _box(app).get("sensor_dirty") else 2)
    except asyncio.CancelledError:
        return


def clear_pending_gdit_if_disabled(app: web.Application) -> int:
    """When the option is off, close pending GDIT jobs so they cannot send later."""
    if GDIT_WORK_COPY:
        return 0
    _calls, outbox = ensure_agent(app)
    closed = outbox.suppress_pending(status="expired", kinds=("gdit",))
    if closed:
        log.info("gdit skip reason=disabled n=%s", len(closed))
    return len(closed)


async def on_startup(app: web.Application) -> None:
    global IN_HA
    box = _box(app)
    box["session"] = ClientSession(timeout=ClientTimeout(total=30))
    IN_HA = _in_ha()
    store = ensure_runtime(app)
    if store is not None and not legacy_enabled():
        try:
            purged = store.purge_no_speech()
        except Exception as exc:  # never block startup on a cleanup pass
            log.warning("no-speech purge failed: %s", type(exc).__name__)
            purged = 0
        if purged:
            log.info("removed %d stored row(s) with no caller speech (rule 2026-12-11)", purged)
    clear_pending_gdit_if_disabled(app)
    scrubbed = ensure_agent(app)[1].scrub_closed_gdit()
    if scrubbed:
        log.info("gdit scrub payloads n=%s", scrubbed)
    if SENDER_DOMAIN_SETUP:
        box["sender_domain_task"] = asyncio.create_task(sender_domain_loop(app))
    box["bg"] = asyncio.create_task(background(app))
    box["contacts_task"] = asyncio.create_task(ensure_contacts(app).run_forever())
    if IN_HA:
        box["commands"] = asyncio.create_task(command_listener(app))
    migration = box.get("migration") or {}
    log.info(
        "CallCatch %s on :%d mock=%s in_ha=%s sensor=%s legacy=%s backend=%s audio_root=%s migration=%s",
        VERSION,
        PORT,
        MOCK and not IN_HA,
        IN_HA,
        SENSOR,
        legacy_enabled(),
        storage_backend(),
        audio_root(),
        migration.get("status"),
    )


async def on_cleanup(app: web.Application) -> None:
    box = _box(app)
    commands = box.get("commands")
    if commands is not None:
        commands.cancel()
    domain_task = box.get("sender_domain_task")
    if domain_task is not None:
        domain_task.cancel()
    contacts_task = box.get("contacts_task")
    if contacts_task is not None:
        contacts_task.cancel()
    task = box.get("bg")
    if task is not None:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
    session = box.get("session")
    if session is not None:
        await session.close()


# Browser hardening for every response (HTML, JS, JSON, audio). HA ingress
# forwards add-on response headers unchanged, so these reach the browser.
# No inline script or style is used by the UI; keep it that way.
CSP = "; ".join(
    [
        "default-src 'none'",
        "script-src 'self'",
        "style-src 'self'",
        "img-src 'self' data:",
        "media-src 'self' blob:",
        "connect-src 'self'",
        "font-src 'self'",
        "base-uri 'none'",
        "form-action 'none'",
        "object-src 'none'",
        "frame-ancestors 'self'",
    ]
)
SECURITY_HEADERS = {
    "Content-Security-Policy": CSP,
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "SAMEORIGIN",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cross-Origin-Resource-Policy": "same-origin",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=(), payment=(), usb=()",
}


@web.middleware
async def security_headers(request: web.Request, handler):
    try:
        resp = await handler(request)
    except web.HTTPException as exc:
        resp = exc
        for key, value in SECURITY_HEADERS.items():
            resp.headers.setdefault(key, value)
        raise
    except Exception as exc:  # noqa: BLE001 - unhandled crash: answer 500 with headers, no details
        log.error("unhandled error on %s: %s", request.path, type(exc).__name__)
        resp = web.json_response({"ok": False, "error": "internal"}, status=500)
    for key, value in SECURITY_HEADERS.items():
        resp.headers.setdefault(key, value)
    if request.path.startswith("/api/") and "Cache-Control" not in resp.headers:
        resp.headers["Cache-Control"] = "private, no-store"
    return resp


# ---- iCloud contacts -> caller-ID directory (0.5.0) ----
# The directory is written under /share/callcatch/private (share:rw; HA Core
# sees the same /share). /config stays read-only: the old
# /config/private/caller_names.json is only read once to seed the manual map.
# Names and numbers are never logged or returned; only counts and reason codes.


def caller_dir() -> pathlib.Path:
    override = (os.environ.get("VM_CALLER_DIR") or "").strip()
    return pathlib.Path(override) if override else pathlib.Path("/share/callcatch/private")


def legacy_caller_file() -> pathlib.Path:
    override = (os.environ.get("VM_LEGACY_CALLER_FILE") or "").strip()
    return pathlib.Path(override) if override else pathlib.Path("/homeassistant/private/caller_names.json")


def ensure_contacts(app: web.Application) -> contacts_sync.ContactsSync:
    box = _box(app)
    sync = box.get("contacts")
    if sync is None:

        def _factory():
            return contacts_sync.aiohttp_transport(
                box["session"], str(OPTS.get("icloud_apple_id") or ""), str(OPTS.get("icloud_app_password") or "")
            )

        import_override = (os.environ.get("VM_CONTACTS_IMPORT_DIR") or "").strip()
        sync = contacts_sync.ContactsSync(
            contacts_sync.Directory(caller_dir(), legacy_caller_file()),
            data_dir() / contacts_sync.STATUS_NAME,
            enabled=bool(OPTS.get("contacts_sync_enabled")),
            apple_id=str(OPTS.get("icloud_apple_id") or ""),
            app_password=str(OPTS.get("icloud_app_password") or ""),
            interval_min=OPTS.get("contacts_sync_interval_min", contacts_sync.DEFAULT_INTERVAL_MIN),
            transport_factory=_factory,
            import_dir=pathlib.Path(import_override) if import_override else None,
            drop_import=bool(OPTS.get("contacts_drop_import")),
        )
        box["contacts"] = sync
    return sync


async def api_contacts_status(request: web.Request) -> web.Response:
    denied = deny_mutation(request)
    if denied:
        return denied
    return web.json_response({"ok": True, **ensure_contacts(request.app).snapshot()})


async def api_contacts_sync(request: web.Request) -> web.Response:
    denied = deny_mutation(request)
    if denied:
        return denied
    snap = await ensure_contacts(request.app).sync_icloud()
    return web.json_response({"ok": snap.get("state") == "ok", **snap})


async def api_contacts_upload(request: web.Request) -> web.Response:
    """Admin-only .vcf import. Read into memory, parsed, merged, discarded."""
    denied = deny_mutation(request)
    if denied:
        return denied
    limit = contacts_sync.UPLOAD_MAX_BYTES
    if (request.content_length or 0) > limit:
        return web.json_response({"ok": False, "error": "too_large", "max_bytes": limit}, status=413)
    buf = bytearray()
    while True:
        chunk = await request.content.read(65536)
        if not chunk:
            break
        buf.extend(chunk)
        if len(buf) > limit:
            return web.json_response({"ok": False, "error": "too_large", "max_bytes": limit}, status=413)
    snap = await ensure_contacts(request.app).import_vcf(bytes(buf))
    buf.clear()
    state = snap.get("state")
    if state == "bad_upload":
        return web.json_response({"ok": False, "error": "bad_upload"}, status=400)
    if state == "too_large":
        return web.json_response({"ok": False, "error": "too_large", "max_bytes": limit}, status=413)
    return web.json_response({"ok": state == "ok", **snap}, status=200 if state == "ok" else 422)


def make_app() -> web.Application:
    app = web.Application(client_max_size=40 * 1024 * 1024, middlewares=[security_headers])
    app[RT] = {}
    app.router.add_get("/api/health", api_health)
    app.router.add_get("/api/diag", api_diag)
    app.router.add_get("/api/voicemails", api_voicemails)
    app.router.add_post("/api/ingest", api_ingest)
    app.router.add_post("/api/clear_one", api_clear_one)
    app.router.add_post("/api/clear_all", api_clear_all)
    app.router.add_post("/api/mark_heard", api_mark_heard)
    app.router.add_post("/api/request_callback", api_request_callback)
    app.router.add_post("/api/callback_status", api_callback_status)
    app.router.add_post("/api/followup", api_followup)
    app.router.add_get("/api/callback_requests", api_callback_requests)
    app.router.add_post("/api/play", api_play)
    app.router.add_get("/api/audio/{call_id}", api_audio)
    app.router.add_get("/api/trust", api_trust_get)
    app.router.add_post("/api/trust/add", api_trust_add)
    app.router.add_post("/api/trust/remove", api_trust_remove)
    app.router.add_post("/api/agent/call", api_agent_call)
    app.router.add_post("/api/agent/hook", api_agent_hook)
    app.router.add_post("/api/agent/telnyx", api_agent_telnyx)
    app.router.add_get("/api/agent/freebusy", api_agent_freebusy)
    app.router.add_get("/api/contacts/status", api_contacts_status)
    app.router.add_post("/api/contacts/sync", api_contacts_sync)
    app.router.add_post("/api/contacts/upload", api_contacts_upload)
    app.router.add_get("/", index)
    app.router.add_static("/", STATIC, show_index=False)
    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)
    return app


# Store migration (plan C3): allow-listed /data files staged in
# /share/.migrate-2026-11-01/voicemail/ by the owner. Destinations are
# relative to data_dir() (/data/callcatch).
SHARE_IMPORT_ALLOW = {
    "inbox.json": "inbox.json",
    "legacy_import.json": "legacy_import.json",
    "drive_queue.json": "drive_queue.json",
}
SHARE_IMPORT: dict = {}


def run_share_import() -> dict:
    """One-shot import before the store opens. Never raises."""
    try:
        result = share_import.import_from_share("voicemail", data_dir(), SHARE_IMPORT_ALLOW)
    except Exception as exc:  # noqa: BLE001 - import must never stop the inbox
        log.error("import_from_share failed: %s", type(exc).__name__)
        result = {"status": "error"}
    SHARE_IMPORT.clear()
    SHARE_IMPORT.update(result)
    return result


def main() -> None:
    logging.getLogger("aiohttp.access").addFilter(NoHealthAccess())
    run_share_import()
    web.run_app(make_app(), host="0.0.0.0", port=PORT, print=lambda *_: None)


if __name__ == "__main__":
    main()
