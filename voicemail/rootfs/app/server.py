#!/usr/bin/env python3
"""CallCatch: Your Personalized Voicemail, behind Supervisor ingress.

The inbox lives in this App's /data store. CallCatch Voice posts transcripts
and audio to /api/ingest with the configured bearer token. Clear, mark heard,
and playback run here. sensor.inbound_voicemails is published for dashboards.

legacy_pyscript=auto keeps the pyscript services when the legacy JSON file is
present, so an existing install keeps working. Slug stays voicemail.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import mimetypes
import os
import pathlib
import re
import sys
import tempfile
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from aiohttp import ClientError, ClientSession, ClientTimeout, WSMsgType, web

import agent_calls
import call_summary
import contacts_sync
import drive_backend
import freebusy
import gdit_copy
import gdit_redact
import gdit_relay
import inbox_store
import legacy_import
import notify_outbox
import smtp_send
import notify_render
import notify_send
import reminders
import sender_domain
import share_import
import telnyx_capture

APP_DIR = pathlib.Path(__file__).resolve().parent
STATIC = APP_DIR / "static"
EXAMPLE = APP_DIR / "example_voicemails.json"
VERSION = "0.9.10"
AUDIO_LIMIT = 25 * 1024 * 1024
SENSOR_RE = re.compile(r"sensor\.[a-z0-9_]+")
RT = web.AppKey("rt", dict)

OPTIONS_PATH = os.environ.get("VM_OPTIONS", "/data/options.json")


def load_options() -> dict:
    try:
        with open(OPTIONS_PATH, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


OPTS = load_options()
PORT = int(os.environ.get("VM_PORT", "8099"))
MOCK = bool(OPTS.get("mock")) or os.environ.get("VM_MOCK") == "1"
SENSOR = (OPTS.get("sensor_entity") or "sensor.inbound_voicemails").strip()
# Blank unless the user sets one. No built-in speaker name.
MEDIA_PLAYER = (OPTS.get("media_player") or "").strip()
_SECRETS: list[str] = []


def remember_secret(value: Any) -> None:
    text = str(value or "")
    if len(text) >= 8 and text not in _SECRETS:
        _SECRETS.append(text)


for _secret_key in (
    "ingest_token",
    "google_service_account_json",
    "google_oauth_client_secret",
    "google_oauth_refresh_token",
    "voice_trust_token",
    "icloud_app_password",
    "icloud_apple_id",
    "agent_token",
    "agentmail_api_key",
    "smtp_password",
    "gdit_relay_token",
    "telnyx_api_key",
    "xai_api_key",
):
    remember_secret(OPTS.get(_secret_key))

INGEST_TOKEN = str(OPTS.get("ingest_token") or "")


def _int_opt(name: str, default: int, lo: int, hi: int) -> int:
    try:
        val = int(OPTS.get(name, default))
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, val))


# 0.7.0 phone agent (CallCatch Line).  Its own bearer, never the ingest token:
# a token equal to ingest_token (or shorter than 32 chars) disables the routes.
_raw_agent_token = str(OPTS.get("agent_token") or "")
AGENT_TOKEN = (
    _raw_agent_token
    if len(_raw_agent_token) >= 32 and _raw_agent_token != INGEST_TOKEN
    else ""
)
AGENT_INACTIVITY_S = _int_opt("agent_inactivity_s", 180, 60, 1800)
HOOK_EXPECTED = bool(OPTS.get("hook_expected", False))
HOOK_GRACE_S = _int_opt("hook_grace_s", 120, 0, 900)
FREEBUSY_CALENDARS = freebusy.parse_calendars(OPTS.get("freebusy_calendars", "calendar.home,calendar.shared"))
FREEBUSY_WINDOW = freebusy.parse_window(OPTS.get("freebusy_window", "08:00-18:00"))
# G1: one deterministic mail route (AgentMail REST), no LLM drain.
MAIL_BACKEND = str(OPTS.get("mail_backend") or "off").strip()
if MAIL_BACKEND not in ("off", "agentmail", "smtp"):
    MAIL_BACKEND = "off"
MAIL_TO = notify_send.parse_recipient(OPTS.get("mail_to", ""))  # one Proton address, or ""
_inbox = str(OPTS.get("agentmail_inbox") or "").strip().lower()
AGENTMAIL_INBOX = _inbox if notify_send.sender_allowed(_inbox) else ""
if _inbox and not AGENTMAIL_INBOX:
    # Value not echoed.  Only the CallCatch sender allowlist may send.
    logging.getLogger("voicemail").warning("agentmail_inbox refused: not on the CallCatch sender allowlist; email off")
AGENTMAIL_API_KEY = str(OPTS.get("agentmail_api_key") or "")
# 0.8.12: SMTP through Proton Bridge on the Mac mini (rule 7).  Private host only,
# TLS always, Bridge certificate pinned by SHA-256, From = Bryson's Proton address.
SMTP = smtp_send.Config(
    host=str(OPTS.get("smtp_host") or ""),
    port=_int_opt("smtp_port", 1026, 1, 65535),
    security=str(OPTS.get("smtp_security") or "starttls").strip().lower(),
    username=str(OPTS.get("smtp_username") or ""),
    password=str(OPTS.get("smtp_password") or ""),
    from_addr=str(OPTS.get("smtp_from") or ""),
    from_name=str(OPTS.get("smtp_from_name") or smtp_send.DEFAULT_NAME),
    pin=str(OPTS.get("smtp_tls_sha256") or ""),
    timeout=_int_opt("smtp_timeout_s", 20, 5, 60),
)
if MAIL_BACKEND == "smtp" and SMTP.problem():
    # Code only; no value is echoed.
    logging.getLogger("voicemail").warning("smtp not ready: %s; email off", SMTP.problem())
MAIL_FROM = SMTP.from_addr if MAIL_BACKEND == "smtp" else AGENTMAIL_INBOX
# Off: do not register a domain or create an inbox.  The key stays in this process.
SENDER_DOMAIN_SETUP = bool(OPTS.get("agentmail_domain_setup", False))
PANEL_BASE_URL = str(OPTS.get("panel_base_url") or "").strip()  # blank: email names the sidebar, no link
EMAIL_FULL_NUMBER = bool(OPTS.get("email_full_number", False))  # off: last 4 only (opt-in at install)
GDIT_REDACT_WORDS = str(OPTS.get("gdit_redact_words") or "")  # private deny-list; never in the repo
_GDIT_WORDS_N = gdit_redact.set_private_words(GDIT_REDACT_WORDS)
GDIT_WORK_COPY = bool(OPTS.get("gdit_work_copy", False))  # off: no work-hours copy (opt-in later)
# 0.9.6: the GDIT notice leaves only through the Mac mini Proton relay (rule 7); never AgentMail.
GDIT_RELAY = gdit_relay.Config(
    url=str(OPTS.get("gdit_relay_url") or ""),
    token=str(OPTS.get("gdit_relay_token") or ""),
    pin=str(OPTS.get("gdit_relay_tls_sha256") or ""),
)
PUSH_SERVICE = str(OPTS.get("push_service") or "").strip()
if PUSH_SERVICE.startswith("notify."):
    PUSH_SERVICE = PUSH_SERVICE[len("notify."):]
LATE_UPDATE_PUSH = bool(OPTS.get("late_update_push", True))
TIMEOUT_NOTIFY_PER_DAY = _int_opt("timeout_notify_per_day", 20, 1, 200)
# Carrier recordings.  Keys come from the add-on option, else the matching env
# name.  They are remembered so a log line that ever contained one is scrubbed.
TELNYX_API_KEY = str(OPTS.get("telnyx_api_key") or os.environ.get("TELNYX_API_KEY") or "")
XAI_API_KEY = str(OPTS.get("xai_api_key") or os.environ.get("XAI_API_KEY") or "")
remember_secret(TELNYX_API_KEY)
remember_secret(XAI_API_KEY)
XAI_STT_MODEL = str(OPTS.get("xai_stt_model") or "grok-voice-transcribe-2.0").strip() or "grok-voice-transcribe-2.0"
TELNYX_DELETE = bool(OPTS.get("telnyx_delete_remote", True))
TELNYX_POLL_S = _int_opt("telnyx_poll_s", 30, 15, 300)
RECORDING_GRACE_S = _int_opt("recording_grace_s", 180, 30, 900)
# Both keys are required.  One without the other must not hold every email for the grace window.
if bool(TELNYX_API_KEY) != bool(XAI_API_KEY):
    _missing = "xai_api_key" if TELNYX_API_KEY else "telnyx_api_key"
    logging.getLogger("voicemail").warning("recording capture off: %s is blank", _missing)
# 0.8.1: only these Telnyx connections are ever read, transcribed, emailed, or
# deleted.  Blank or invalid means capture stays off (fail closed).
TELNYX_CONNECTION_IDS = telnyx_capture.parse_connection_ids(OPTS.get("telnyx_connection_ids"))
if TELNYX_API_KEY and XAI_API_KEY and not TELNYX_CONNECTION_IDS:
    logging.getLogger("voicemail").warning("recording capture off: telnyx_connection_ids is blank or invalid")
CAPTURE_ON = bool(TELNYX_API_KEY and XAI_API_KEY and TELNYX_CONNECTION_IDS)
# CallCatch Voice owns the allow / block lists in its /data. The inbox edits
# them through its own ingress-gated routes, which forward with this bearer
# to Voice on the Supervisor network. Blank = lists not editable here.
_TRUST_URL_RE = re.compile(r"^http://([a-z0-9][a-z0-9\-]{0,62}):(\d{2,5})/?$")


def voice_trust_base(raw: Any) -> str:
    """Only http://<addon-hostname>:<port>. No dots, so never a public host."""
    text = str(raw or "").strip()
    m = _TRUST_URL_RE.fullmatch(text)
    if not m:
        return ""
    return f"http://{m.group(1)}:{m.group(2)}"


VOICE_TRUST_BASE = voice_trust_base(OPTS.get("voice_trust_url"))
VOICE_TRUST_TOKEN = str(OPTS.get("voice_trust_token") or "")


def _token_from_s6_env(name: str) -> str:
    """S6 keeps container env under /run/s6/container_environment/NAME."""
    for base in ("/run/s6/container_environment", "/var/run/s6/container_environment"):
        path = pathlib.Path(base) / name
        try:
            val = path.read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if val:
            return val
    return ""


def _supervisor_token() -> str:
    return (
        os.environ.get("SUPERVISOR_TOKEN")
        or os.environ.get("HASSIO_TOKEN")
        or _token_from_s6_env("SUPERVISOR_TOKEN")
        or _token_from_s6_env("HASSIO_TOKEN")
        or ""
    ).strip()


def _in_ha() -> bool:
    return bool(_supervisor_token())


IN_HA = False
_raw_allow = os.environ.get("VM_ALLOW", "172.30.0.0/16")
ALLOW = [a for a in _raw_allow.split(",") if a]
if MOCK and not _in_ha():
    ALLOW = []
SUPERVISOR_INGRESS_IP = os.environ.get("VM_INGRESS_IP", "172.30.32.2").strip() or "172.30.32.2"

logging.basicConfig(
    level=getattr(logging, str(OPTS.get("log_level", "info")).upper(), logging.INFO),
    format="%(asctime)s %(levelname)s voicemail: %(message)s",
    stream=sys.stdout,
)
log = logging.getLogger("voicemail")

# 0.4.2: drop only successful (2xx) access lines for exactly GET /api/health (Supervisor watchdog / HEALTHCHECK).
# Anchored on the full request line + status, so errors, other methods, query strings and /api/healthz still log.
# aiohttp default access format: %a %t "%r" %s ... -> match from line start so a UA/Referer
# containing the health request line cannot hide another request.
_HEALTH_OK = re.compile(r'^\S+ \[[^\]]*\] "GET /api/health HTTP/1\.[01]" 2\d\d ')


class NoHealthAccess(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        return _HEALTH_OK.match(record.getMessage()) is None

PHONE_RE = re.compile(r"(?<!\d)(\+?1?[\s\-.]?\(?\d{3}\)?[\s\-.]?\d{3}[\s\-.]?\d{4})(?!\d)")


def redact(text: Any) -> str:
    rendered = str(text)
    tok = _supervisor_token()
    if tok and len(tok) >= 4:
        rendered = rendered.replace(tok, "***")
    for secret in _SECRETS:
        if secret and secret in rendered:
            rendered = rendered.replace(secret, "***")
    if "PRIVATE KEY" in rendered:
        return "[redacted]"
    return rendered


def digits(n: Any) -> str:
    return inbox_store.digits(n)


def tel_href(caller: Any) -> str | None:
    return inbox_store.tel_href(caller)


def data_dir() -> pathlib.Path:
    override = (os.environ.get("VM_DATA_DIR") or "").strip()
    if override:
        return pathlib.Path(override)
    default = pathlib.Path("/data/callcatch")
    parent = default.parent
    if parent.is_dir() and os.access(parent, os.W_OK):
        return default
    # Local preview has no Supervisor /data volume.
    if MOCK:
        return pathlib.Path(tempfile.gettempdir()) / "callcatch"
    return default


def audio_dir_option() -> pathlib.Path | None:
    raw = (os.environ.get("VM_AUDIO_DIR") or OPTS.get("audio_dir") or "").strip()
    if not raw or raw in (".", "/"):
        return None
    return pathlib.Path(raw)


def audio_root() -> pathlib.Path:
    """New recordings. /media/callcatch, else /share/callcatch, else /data. Never /local."""
    override = (os.environ.get("VM_AUDIO_ROOT") or "").strip()
    if override:
        return pathlib.Path(override)
    for parent in (pathlib.Path("/media"), pathlib.Path("/share")):
        if parent.is_dir() and os.access(parent, os.W_OK):
            return parent / "callcatch"
    return data_dir() / "audio"


def legacy_paths() -> list[pathlib.Path]:
    return legacy_import.legacy_candidates(os.environ.get("VM_LEGACY_PATHS", ""))


def legacy_enabled() -> bool:
    setting = OPTS.get("legacy_pyscript", "auto")
    return inbox_store.legacy_mode(setting, legacy_import.legacy_file_exists(legacy_paths()))


def storage_backend() -> str:
    val = str(OPTS.get("storage_backend") or "local").strip()
    return val if val in ("local", "google_drive") else "local"


def keep_local_copy() -> bool:
    if "keep_local_copy" not in OPTS:
        return True
    return bool(OPTS.get("keep_local_copy"))


def drive_ready() -> bool:
    if storage_backend() != "google_drive":
        return False
    if not str(OPTS.get("google_drive_folder_id") or "").strip():
        return False
    if drive_backend.parse_service_account(str(OPTS.get("google_service_account_json") or "")):
        return True
    return bool(
        str(OPTS.get("google_oauth_refresh_token") or "").strip()
        and str(OPTS.get("google_oauth_client_id") or "").strip()
        and str(OPTS.get("google_oauth_client_secret") or "").strip()
    )


def mirror_dirs() -> list[pathlib.Path]:
    paths = []
    for part in os.environ.get("VM_MIRROR_DIRS", "").split(","):
        part = part.strip()
        if part:
            paths.append(pathlib.Path(part))
    paths.extend(
        [
            pathlib.Path("/media/voicemail"),
            pathlib.Path("/share/twilio_house_voice/voicemail"),
        ]
    )
    legacy_audio = audio_dir_option()
    if legacy_audio is not None:
        paths.append(legacy_audio)
    return paths


def pretty_date_short(item: dict) -> str:
    return (
        item.get("date_display")
        or item.get("timestamp_display")
        or (str(item.get("date") or "")[:10])
        or ""
    )


# Display labels only. Saved text keeps whatever the bridge wrote (often "House:").
_SPEAKER_LINE = re.compile(
    r"^(?P<indent>[ \t]*)(?P<label>house|assistant|agent|caller)[ \t]*:[ \t]*(?P<rest>.*)$",
    re.IGNORECASE,
)


def map_speaker_line(line: str) -> str:
    """Map a leading speaker prefix. house/assistant/agent → Assistant, caller → Caller."""
    match = _SPEAKER_LINE.match(line)
    if not match:
        return line
    name = "Caller" if match.group("label").casefold() == "caller" else "Assistant"
    rest = match.group("rest")
    indent = match.group("indent")
    if rest:
        return f"{indent}{name}: {rest}"
    return f"{indent}{name}:"


def map_speaker_text(text: Any) -> Any:
    """Display-only speaker labels. Non-strings and stored records are not rewritten."""
    if not isinstance(text, str) or not text:
        return text
    parts = re.split(r"(\r\n|\n|\r)", text)
    return "".join(
        part if part in ("\n", "\r\n", "\r") else map_speaker_line(part) for part in parts
    )


def audio_file_for(call_id: str) -> pathlib.Path | None:
    """Read-only lookup in the legacy audio_dir option. Not a write target."""
    root = audio_dir_option()
    safe = inbox_store.safe_id(call_id)
    if not safe or root is None or not root.is_dir():
        return None
    for ext in inbox_store.AUDIO_EXTS:
        path = root / f"{safe}.{ext}"
        if path.is_file():
            return path
    return None


def normalize_item(raw: dict) -> dict:
    caller = (
        raw.get("caller_title")
        or raw.get("caller_pretty")
        or raw.get("caller_display")
        or raw.get("caller")
        or "Unknown"
    )
    number = raw.get("caller_pretty") or raw.get("caller_display") or raw.get("caller") or ""
    cid = str(raw.get("call_id") or "").strip()
    audio_url = raw.get("audio_url") or ""
    has_audio = bool(raw.get("has_audio")) or bool(audio_url) or bool(cid and audio_file_for(cid))
    snippet_raw = raw.get("snippet") or ""
    transcript_raw = raw.get("transcript") or snippet_raw or ""
    summary = call_summary.for_display(call_summary.stored_or_extract(raw))
    facts = call_summary.card(raw)
    follow_state = inbox_store.effective_followup(raw)
    return {
        "voicemail_id": raw.get("voicemail_id") or raw.get("message_id") or cid,
        "caller_title": str(caller),
        "caller_pretty": str(number),
        "caller_digits": digits(raw.get("caller") or number),
        "tel": tel_href(raw.get("caller") or number),
        "date_display": pretty_date_short(raw),
        "timestamp_display": raw.get("timestamp_display") or pretty_date_short(raw),
        "snippet": map_speaker_text(snippet_raw[:180] if isinstance(snippet_raw, str) else snippet_raw),
        "transcript": map_speaker_text(transcript_raw),
        "heard": bool(raw.get("heard")),
        "has_audio": has_audio,
        "audio_url": audio_url,
        "call_id": cid,
        "duration_sec": int(raw.get("duration_sec") or 0),
        "duration_display": raw.get("duration_display") or "",
        "missed_call": bool(raw.get("missed_call")),
        "business": bool(raw.get("business")),
        "short_id": raw.get("short_id") or "",
        "stir": inbox_store.stir_summary(raw.get("stir_verstat")),
        "trust_verdict": raw.get("trust_verdict") or "",
        "summary": summary,
        "followup_state": follow_state,
        "triage": inbox_store.triage_bucket(raw),
        "followup_due": str(raw.get("followup_due") or "") if follow_state == "snoozed" else "",
        "alert_silent": call_summary.alert_silent(raw),
        "known_contact": call_summary.known_contact(raw),
        "card": facts,
        "draft": call_summary.build_draft(facts),
        "history": inbox_store.masked_history(raw),
        **callback_view(raw),
        # 0.5.5: list preview is always masked server-side (never the raw snippet). Detail keeps full text.
        "preview": (summary.get("reason") or "")
        or call_summary.fallback_line({"snippet": map_speaker_text(snippet_raw) if isinstance(snippet_raw, str) else ""})
        or call_summary.fallback_line({"transcript": map_speaker_text(transcript_raw) if isinstance(transcript_raw, str) else ""}),
        "recording_verbatim": bool(raw.get("recording_verbatim")),
    }


def read_store_file() -> dict | None:
    """Legacy read path when the Core sensor is unreachable."""
    for path in legacy_paths():
        if not path.is_file():
            continue
        try:
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError) as exc:
            log.warning("store %s: %s", path.name, type(exc).__name__)
            continue
        if isinstance(data, dict):
            values = list(data.values())
            items = values if values and isinstance(values[0], dict) else []

            def _key(it):
                return str(it.get("date") or it.get("detected_at") or "")

            items.sort(key=_key, reverse=True)
            return {
                "state": str(len(items)),
                "attributes": {
                    "voicemails": items,
                    "unheard": sum(1 for x in items if not x.get("heard")),
                    "source": "file",
                },
            }
    return None


MAX_STORE_BYTES = 8_000_000
MASK_CHAR = "\u2022"


def read_store_rows() -> dict[str, dict] | None:
    """Full pyscript rows keyed by voicemail_id, read-only.

    The pyscript sensor may publish redacted rows (masked numbers, no
    transcript). The full rows live in the pyscript store file, which this
    add-on already maps read-only. None means no readable store, so the
    caller falls back to the sensor rows as they are.
    """
    for path in legacy_paths():
        if not path.is_file():
            continue
        try:
            if path.stat().st_size > MAX_STORE_BYTES:
                log.warning("store %s: too-large", path.name)
                continue
            # Read-only. Never open this path for write.
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError) as exc:
            log.warning("store %s: %s", path.name, type(exc).__name__)
            continue
        if not isinstance(data, dict):
            continue
        return {str(k): v for k, v in data.items() if isinstance(v, dict)}
    return None


def merge_store_row(sensor_row: dict, full: dict[str, dict] | None) -> dict:
    """Overlay the full store row on a sensor row, joined by voicemail_id.

    Sensor order, heard state and computed display fields are kept; numbers,
    transcript and snippet come from the store. A caller_title the sensor
    masked is dropped so the full number is shown instead.
    """
    if not full:
        return sensor_row
    vid = str(sensor_row.get("voicemail_id") or "")
    key = vid if vid in full else None
    if key is None and vid.startswith("vm-"):
        # The redacted sensor publishes a number-derived id as "vm-<short_id>".
        sid = vid[3:].upper()
        for k, r in full.items():
            if str(r.get("short_id") or pyscript_short_id(k)).upper() == sid:
                key = k
                break
    if key is None:
        return sensor_row
    row = full[key]
    merged = dict(sensor_row)
    for field, value in row.items():
        if field == "heard":
            continue
        if value in (None, "") and merged.get(field) not in (None, ""):
            continue
        merged[field] = value
    title = merged.get("caller_title")
    if isinstance(title, str) and MASK_CHAR in title:
        merged.pop("caller_title", None)
    merged["voicemail_id"] = key  # full id, so clear/mark-heard hit the store key
    merged.pop("redacted", None)
    return merged


def pyscript_short_id(vid: str) -> str:
    """Same FNV-1a 64-bit short id the pyscript computes (_short_id)."""
    h = 14695981039346656037
    for b in str(vid).encode("utf-8"):
        h = ((h ^ b) * 1099511628211) & 0xFFFFFFFFFFFFFFFF
    return f"{h:016X}"[-10:]


def token_ok(presented: str, expected: str) -> bool:
    if not expected or not presented:
        return False
    left = hashlib.sha256(presented.encode("utf-8")).digest()
    right = hashlib.sha256(expected.encode("utf-8")).digest()
    return hmac.compare_digest(left, right)


def _box(app) -> dict:
    """Mutable runtime state.

    aiohttp freezes the Application mapping once startup begins, so later
    updates go in this dict, which is inserted before the app starts.
    """
    box = app.get(RT)
    if isinstance(box, dict):
        return box
    box = {}
    app[RT] = box
    return box


def ensure_runtime(app: web.Application) -> inbox_store.VoicemailStore:
    box = _box(app)
    existing = box.get("store")
    if existing is not None:
        return existing
    store = inbox_store.VoicemailStore(data_dir() / "inbox.json", audio_root())
    box["store"] = store
    # While pyscript still owns the live inbox, do not snapshot it or write the
    # once-only marker. The copy runs on the start where legacy mode is off.
    if legacy_enabled():
        box["migration"] = {"status": "deferred"}
    else:
        box["migration"] = legacy_import.import_legacy_once(
            store,
            legacy_paths(),
            data_dir() / "legacy_import.json",
            mirror_dirs(),
        )
    if drive_ready() and box.get("session") is not None:
        client = _build_drive_client(app)
        queue = drive_backend.DriveQueue(
            data_dir() / "drive_queue.json",
            client,
            store,
            keep_local_copy(),
        )
        box["drive_client"] = client
        box["drive_queue"] = queue
        for item in store.list_items():
            if item.get("drive_status") != "uploaded":
                queue.enqueue_upload(str(item.get("voicemail_id") or ""))
    box["sensor_dirty"] = True
    return store


def _build_drive_client(app: web.Application) -> drive_backend.DriveClient:
    raw = str(OPTS.get("google_service_account_json") or "")
    account = drive_backend.parse_service_account(raw)
    oauth = None
    if account is None:
        oauth = {
            "refresh_token": str(OPTS.get("google_oauth_refresh_token") or ""),
            "client_id": str(OPTS.get("google_oauth_client_id") or ""),
            "client_secret": str(OPTS.get("google_oauth_client_secret") or ""),
        }
        if account is None and raw:
            remember_secret(raw)

    async def transport(method, url, headers, body):
        session = _box(app).get("session")
        if session is None:
            raise RuntimeError("no-session")
        timeout = ClientTimeout(total=60)
        async with session.request(method, url, headers=headers, data=body, timeout=timeout) as resp:
            return resp.status, await resp.read()

    return drive_backend.DriveClient(
        folder_id=str(OPTS.get("google_drive_folder_id") or ""),
        service_account=account,
        oauth=oauth,
        transport=transport,
        secrets=list(_SECRETS),
        log=log,
    )


async def ha_get_state(session: ClientSession, entity_id: str) -> dict | None:
    if MOCK and not _in_ha():
        return json.loads(EXAMPLE.read_text(encoding="utf-8"))
    if _in_ha():
        url = f"http://supervisor/core/api/states/{entity_id}"
        hdr = {"Authorization": f"Bearer {_supervisor_token()}"}
        try:
            async with session.get(url, headers=hdr) as resp:
                if resp.status == 200:
                    return await resp.json()
                log.warning("states %s -> HTTP %s", entity_id, resp.status)
        except Exception as exc:  # noqa: BLE001
            log.warning("states %s error: %s", entity_id, type(exc).__name__)
    store = read_store_file()
    if store:
        return store
    return None


async def ha_call_service(
    session: ClientSession, domain: str, service: str, data: dict | None = None
) -> tuple[int, Any]:
    if MOCK and not _in_ha():
        return 200, {"ok": True, "mock": True, "domain": domain, "service": service, "data": data}
    if not _in_ha():
        return 503, {"ok": False, "error": "not-in-ha"}
    url = f"http://supervisor/core/api/services/{domain}/{service}"
    hdr = {
        "Authorization": f"Bearer {_supervisor_token()}",
        "Content-Type": "application/json",
    }
    # SA L4 (0.8.12): bounded, so a hung HA cannot stall the capture loop in an alert hook.
    async with session.post(url, headers=hdr, json=data or {}, timeout=ClientTimeout(total=10)) as resp:
        try:
            body = await resp.json(content_type=None)
        except Exception:
            body = await resp.text()
        return resp.status, body


_EVENT_TYPE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
CALLBACK_EVENT = "callcatch_callback_requested"
# 0.8.12: the only other event this App may fire (a failed Telnyx delete).  Payload has no PII.
ALLOWED_EVENTS = frozenset({CALLBACK_EVENT, "callcatch_telnyx_delete_failed"})


def _log_safe(message: str) -> None:
    """Info log with phone runs masked. Never pass tokens or raw numbers on purpose."""
    log.info("%s", call_summary.mask_phone_runs(message))


def callback_view(raw: dict) -> dict:
    """Admin panel fields. The note is plain text; it is not copied onto the sensor."""
    status = str(raw.get("callback_status") or "")
    if status not in inbox_store.CALLBACK_STATUSES:
        status = ""
    note = re.sub(r"\s+", " ", call_summary.plain_text(raw.get("callback_note") or "")).strip()[:160]
    return {
        "callback_status": status,
        "callback_requested_at": str(raw.get("callback_requested_at") or "") if status else "",
        "callback_status_at": str(raw.get("callback_status_at") or "") if status else "",
        "callback_note": note if status else "",
    }


def callback_event_data(item: dict, requested_at: str) -> dict:
    """HA event payload. Masked like the sensor: no full From number.

    The shared sensor never publishes the raw caller, so this event does not
    either. Display name is the spoken name when there is one.
    """
    summary = call_summary.stored_or_extract(item)
    sensor_bits = call_summary.for_sensor(summary)
    reason = (sensor_bits.get("summary_reason") or call_summary.fallback_line(item) or "")[:120]
    name = call_summary.mask_phone_runs(call_summary.plain_text(summary.get("name") or "")).strip()[:80]
    if not name:
        label = call_summary.caller_label(item)
        if label and "•" not in label and any(ch.isalpha() for ch in label):
            name = label[:80]
    caller = item.get("caller") or item.get("caller_pretty") or ""
    return {
        "voicemail_id": str(item.get("voicemail_id") or ""),
        "from_masked": call_summary.mask_number(call_summary.strip_format(caller)),
        "display_name": name,
        "summary": reason,
        "requested_at": requested_at,
    }


def _masked_from(item: dict) -> str:
    caller = item.get("caller") or item.get("caller_pretty") or ""
    return call_summary.mask_number(call_summary.strip_format(caller)) or "none"


async def ha_fire_event(session: ClientSession | None, event_type: str, data: dict) -> tuple[int, Any]:
    """POST one Home Assistant event. This never places a call."""
    if event_type not in ALLOWED_EVENTS or not _EVENT_TYPE.fullmatch(event_type):
        return 400, {"ok": False, "error": "bad-event"}
    vid = str((data or {}).get("voicemail_id") or "")[:80]
    if not _in_ha():
        _log_safe(f"event {event_type} mock id={vid}")
        return 200, {"ok": True, "mock": True}
    if session is None:
        _log_safe(f"event {event_type} skipped id={vid}")
        return 0, {"skipped": True}
    url = f"http://supervisor/core/api/events/{event_type}"
    hdr = {
        "Authorization": f"Bearer {_supervisor_token()}",
        "Content-Type": "application/json",
    }
    try:
        async with session.post(url, headers=hdr, json=data or {}, timeout=ClientTimeout(total=10)) as resp:
            try:
                body = await resp.json(content_type=None)
            except Exception:
                body = await resp.text()
            if not 200 <= resp.status < 300:
                log.warning("event %s HTTP %s", event_type, resp.status)
            return resp.status, body
    except Exception as exc:  # noqa: BLE001
        log.warning("event %s error: %s", event_type, type(exc).__name__)
        return 0, {"ok": False}


async def ha_set_state(session: ClientSession, entity_id: str, payload: dict) -> tuple[int, Any]:
    if not _in_ha():
        return 0, {"skipped": True}
    url = f"http://supervisor/core/api/states/{entity_id}"
    hdr = {
        "Authorization": f"Bearer {_supervisor_token()}",
        "Content-Type": "application/json",
    }
    try:
        async with session.post(url, headers=hdr, json=payload) as resp:
            try:
                body = await resp.json(content_type=None)
            except Exception:
                body = await resp.text()
            return resp.status, body
    except Exception as exc:  # noqa: BLE001
        log.warning("set state failed: %s", type(exc).__name__)
        return 0, {"ok": False}


async def publish_now(app: web.Application) -> bool:
    if legacy_enabled() or not _in_ha():
        return True
    if not SENSOR_RE.fullmatch(SENSOR):
        log.warning("sensor entity refused")
        return False
    session = _box(app).get("session")
    store = _box(app).get("store")
    if session is None or store is None:
        return False
    items = store.list_items()
    payload = inbox_store.sensor_state(items)
    payload.setdefault("attributes", {})["publisher"] = VERSION
    payload["attributes"]["badge"] = reminders.badge_count(items)
    if AGENT_TOKEN:
        # R3-L1: phone-agent notices closed unsent after a long hold (count only).
        _calls, outbox = ensure_agent(app)
        payload.setdefault("attributes", {})["notices_expired"] = outbox.counts()["expired"]
    status, _body = await ha_set_state(session, SENSOR, payload)
    if 200 <= status < 300:
        return True
    log.warning("sensor publish HTTP %s", status)
    return False


def _ip_allowed(peer: str) -> bool:
    if not ALLOW:
        return True
    if peer in ALLOW:
        return True
    for entry in ALLOW:
        if entry.endswith("/16") and entry.count(".") >= 1:
            prefix = ".".join(entry.split("/")[0].split(".")[:2]) + "."
            if peer.startswith(prefix):
                return True
        if entry.endswith("/24"):
            prefix = ".".join(entry.split("/")[0].split(".")[:3]) + "."
            if peer.startswith(prefix):
                return True
    return False


def deny_client(request: web.Request) -> web.Response | None:
    if not ALLOW:
        return None
    peer = request.remote or ""
    if not _ip_allowed(peer):
        return web.Response(status=403, text="forbidden")
    return None


def _ingress_user_id(request: web.Request) -> str:
    return (
        (request.headers.get("X-Remote-User-Id") or "").strip()
        or (request.headers.get("X-Hass-User-ID") or "").strip()
    )


def deny_fetch_site_required(request: web.Request) -> web.Response | None:
    """0.9.9 (SA info): for clear_one and test_send, Sec-Fetch-Site must be present and be
    same-origin or none.  A missing header is refused."""
    site = (request.headers.get("Sec-Fetch-Site") or "").strip().lower()
    if site not in ("same-origin", "none"):
        return web.json_response({"ok": False, "error": "fetch-site-required"}, status=403)
    return None


def deny_mutation(request: web.Request) -> web.Response | None:
    """Gate clear/play/mark_heard to authenticated Supervisor ingress sessions."""
    denied = deny_client(request)
    if denied:
        return denied
    # CSRF: a browser POST from another site/origin carries Sec-Fetch-Site.
    if str(getattr(request, "method", "") or "").upper() == "POST":
        site = (request.headers.get("Sec-Fetch-Site") or "").strip().lower()
        if site and site != "same-origin":
            return web.json_response({"ok": False, "error": "cross-site"}, status=403)
    peer = request.remote or ""
    if peer != SUPERVISOR_INGRESS_IP:
        return web.json_response(
            {
                "ok": False,
                "error": "ingress-only",
                "detail": "mutations require Supervisor ingress proxy",
            },
            status=403,
        )
    if not _ingress_user_id(request):
        return web.json_response(
            {
                "ok": False,
                "error": "ingress-user-required",
                "detail": "mutations require X-Remote-User-Id from HA ingress session",
            },
            status=403,
        )
    return None


def bearer_header(request: web.Request) -> str:
    """Authorization bearer only. Body fields and other headers are not tokens."""
    auth = request.headers.get("Authorization") or ""
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return ""


def deny_sensitive_read(request: web.Request) -> web.Response | None:
    """Inbox, audio, and diag: ingress session, or the ingest bearer.

    A sibling on 172.30.0.0/16 without one of those is refused.
    """
    denied = deny_client(request)
    if denied:
        return denied
    if token_ok(bearer_header(request), INGEST_TOKEN):
        return None
    return deny_mutation(request)


def media_source_for(item: dict | None) -> str | None:
    if not item or not item.get("audio_local") or not item.get("audio_name"):
        return None
    root = audio_root().resolve()
    media = pathlib.Path("/media").resolve()
    try:
        rel = root.relative_to(media)
    except ValueError:
        return None
    name = pathlib.Path(str(item["audio_name"])).name
    prefix = rel.as_posix()
    if prefix == ".":
        return f"media-source://media_source/local/{name}"
    return f"media-source://media_source/local/{prefix}/{name}"


def _content_type(path: pathlib.Path) -> str:
    return mimetypes.guess_type(str(path))[0] or "application/octet-stream"


async def api_health(_request: web.Request) -> web.Response:
    return web.Response(text="ok\n", content_type="text/plain")


DRY_RUN_ENTITY = "input_boolean.work_forward_dry_run"
PIPELINE_ENTITY = "sensor.voicemail_pipeline"
# Phone-agent email + push have their own switch, separate from work_forward,
# so making these notices live never makes the work-forward pipeline live.
NOTIFY_DRY_RUN_ENTITY = "input_boolean.callcatch_notify_dry_run"


async def dry_run_status(app: web.Application) -> dict:
    """Read-only view of the house dry_run controls. Never writes anything.

    blueprint_default_input is a hard-coded constant: the blueprint's dry_run
    input default. It is not read from any live automation.
    """
    out = {"work_forward_dry_run": "unknown", "push_owner": "unknown", "blueprint_default_input": "on"}
    session = _box(app).get("session")
    if not _in_ha() or session is None:
        return out
    hdr = {"Authorization": f"Bearer {_supervisor_token()}"}
    for entity_id in (DRY_RUN_ENTITY, PIPELINE_ENTITY):
        try:
            async with session.get(
                f"http://supervisor/core/api/states/{entity_id}", headers=hdr, timeout=ClientTimeout(total=5)
            ) as resp:
                if resp.status != 200:
                    continue
                body = await resp.json()
        except Exception as exc:  # noqa: BLE001
            log.warning("dry_run status %s error: %s", entity_id, type(exc).__name__)
            continue
        if entity_id == DRY_RUN_ENTITY:
            state = str(body.get("state", "")).lower()
            out["work_forward_dry_run"] = state if state in ("on", "off") else "unknown"
        else:
            owner = (body.get("attributes") or {}).get("push_owner")
            out["push_owner"] = str(owner) if owner in ("pyscript", "blueprint") else "unknown"
    return out


async def api_diag(request: web.Request) -> web.Response:
    denied = deny_sensitive_read(request)
    if denied:
        return denied
    tok = _supervisor_token()
    box = _box(request.app)
    migration = box.get("migration") or {}
    queue = box.get("drive_queue")
    return web.json_response(
        {
            "ok": True,
            "v": VERSION,
            "in_ha": bool(tok),
            "token_present": bool(tok),
            "mock": MOCK and not bool(tok),
            "sensor": SENSOR,
            "media_player": MEDIA_PLAYER,
            "ingress_ip": SUPERVISOR_INGRESS_IP,
            "mutation_trust": "ingress-user",
            "legacy_pyscript": legacy_enabled(),
            "storage_backend": storage_backend(),
            "keep_local_copy": keep_local_copy(),
            "ingest_configured": bool(INGEST_TOKEN),
            "trust_configured": bool(VOICE_TRUST_BASE and VOICE_TRUST_TOKEN),
            "contacts": ensure_contacts(request.app).snapshot(),
            "drive_configured": drive_ready(),
            "audio_root": str(audio_root()),
            "queue_depth": len(queue.jobs()) if queue is not None else 0,
            "migration": migration.get("status"),
            "import_from_share": SHARE_IMPORT.get("status") or "not_run",
            "import_marker": (data_dir() / share_import.MARKER_NAME).exists(),
            "dry_run": await dry_run_status(request.app),
            "agent": agent_diag(request.app),
            "sender_domain": sender_domain_view(request.app),
        }
    )


async def api_voicemails(request: web.Request) -> web.Response:
    denied = deny_sensitive_read(request)
    if denied:
        return denied
    if legacy_enabled():
        session: ClientSession = _box(request.app)["session"]
        state = await ha_get_state(session, SENSOR)
        if not state:
            return web.json_response(
                {"ok": False, "error": "sensor-unavailable", "count": 0, "voicemails": []},
                status=502,
            )
        attrs = state.get("attributes") or {}
        raw_list = attrs.get("voicemails") or []
        full = read_store_rows()
        merged = [merge_store_row(x, full) for x in raw_list if isinstance(x, dict)]
        items = [normalize_item(x) for x in merged]
        return web.json_response(
            {
                "ok": True,
                "v": VERSION,
                "mock": MOCK and not _in_ha(),
                "legacy_pyscript": True,
                "rows_from": "store" if full is not None else "sensor",
                "count": len(items),
                "state": state.get("state"),
                "unheard": attrs.get("unheard"),
                "sensor": SENSOR,
                "media_player": MEDIA_PLAYER,
                "voicemails": items,
            }
        )
    store = ensure_runtime(request.app)
    rows = store.list_items()
    if not rows and MOCK and not _in_ha():
        state = json.loads(EXAMPLE.read_text(encoding="utf-8"))
        attrs = state.get("attributes") or {}
        items = [normalize_item(x) for x in (attrs.get("voicemails") or []) if isinstance(x, dict)]
        return web.json_response(
            {
                "ok": True,
                "v": VERSION,
                "mock": True,
                "legacy_pyscript": False,
                "count": len(items),
                "state": state.get("state"),
                "unheard": attrs.get("unheard"),
                "sensor": SENSOR,
                "media_player": MEDIA_PLAYER,
                "voicemails": items,
            }
        )
    items = [normalize_item(row) for row in rows]
    unheard = sum(1 for row in items if not row.get("heard"))
    return web.json_response(
        {
            "ok": True,
            "v": VERSION,
            "mock": False,
            "legacy_pyscript": False,
            "count": len(items),
            "state": str(len(items)),
            "unheard": unheard,
            "sensor": SENSOR,
            "media_player": MEDIA_PLAYER,
            "voicemails": items,
        }
    )


async def _after_change(app: web.Application) -> bool:
    box = _box(app)
    box["sensor_dirty"] = True
    if box.get("session") is None:
        return False
    ok = await publish_now(app)
    if ok:
        box["sensor_dirty"] = False
    return ok


async def api_clear_one(request: web.Request) -> web.Response:
    denied = deny_mutation(request) or deny_fetch_site_required(request)
    if denied:
        return denied
    body = await request.json()
    vid = (body.get("voicemail_id") or body.get("message_id") or "").strip()
    if not vid:
        return web.json_response({"ok": False, "error": "voicemail_id required"}, status=400)
    if legacy_enabled():
        status, resp = await ha_call_service(
            _box(request.app)["session"],
            "pyscript",
            "inbound_voicemail_clear_one",
            {"voicemail_id": vid},
        )
        return web.json_response(
            {"ok": status < 300, "status": status, "result": resp},
            status=status if status >= 400 else 200,
        )
    store = ensure_runtime(request.app)
    removed = store.clear_one(vid)
    if removed is None:
        return web.json_response({"ok": False, "error": "not-found"}, status=404)
    if removed.get("recording_name") or removed.get("agent_ref"):
        cap = ensure_capture(request.app)
        cap.unlink(str(removed.get("recording_name") or ""))
        cap.redact(ref=str(removed.get("agent_ref") or ""), filename=str(removed.get("recording_name") or ""))
    queue = _box(request.app).get("drive_queue")
    if queue is not None:
        queue.enqueue_delete(removed)
    await _after_change(request.app)
    return web.json_response({"ok": True, "voicemail_id": vid})


async def api_clear_all(request: web.Request) -> web.Response:
    denied = deny_mutation(request)
    if denied:
        return denied
    if legacy_enabled():
        status, resp = await ha_call_service(
            _box(request.app)["session"], "pyscript", "inbound_voicemail_clear", {}
        )
        return web.json_response(
            {"ok": status < 300, "status": status, "result": resp},
            status=status if status >= 400 else 200,
        )
    store = ensure_runtime(request.app)
    removed = store.clear_all()
    cap = ensure_capture(request.app)
    for item in removed:
        if item.get("recording_name") or item.get("agent_ref"):
            cap.unlink(str(item.get("recording_name") or ""))
            cap.redact(ref=str(item.get("agent_ref") or ""), filename=str(item.get("recording_name") or ""))
    queue = _box(request.app).get("drive_queue")
    if queue is not None:
        for item in removed:
            queue.enqueue_delete(item)
    await _after_change(request.app)
    return web.json_response({"ok": True, "cleared": len(removed)})


async def api_mark_heard(request: web.Request) -> web.Response:
    denied = deny_mutation(request)
    if denied:
        return denied
    body = await request.json()
    data = {}
    if body.get("short_id"):
        data["short_id"] = body["short_id"]
    if body.get("voicemail_id"):
        data["voicemail_id"] = body["voicemail_id"]
    if not data:
        return web.json_response({"ok": False, "error": "id required"}, status=400)
    if legacy_enabled():
        status, resp = await ha_call_service(
            _box(request.app)["session"], "pyscript", "inbound_voicemail_mark_heard", data
        )
        return web.json_response(
            {"ok": status < 300, "status": status, "result": resp},
            status=status if status >= 400 else 200,
        )
    store = ensure_runtime(request.app)
    found = store.mark_heard(
        voicemail_id=str(data.get("voicemail_id") or ""),
        short_id=str(data.get("short_id") or ""),
    )
    if not found:
        return web.json_response({"ok": False, "error": "not-found"}, status=404)
    await _after_change(request.app)
    return web.json_response({"ok": True})


def _callback_id(body: dict) -> str:
    return str(body.get("voicemail_id") or body.get("message_id") or "").strip()[:80]


async def api_request_callback(request: web.Request) -> web.Response:
    """Queue a callback request. Records pending state and fires an HA event.

    Does not dial. A second request while pending returns the current row.
    ``dry_run`` in the body is ignored: the request is still recorded, and
    this route still does not place a call.
    """
    denied = deny_mutation(request)
    if denied:
        return denied
    if legacy_enabled():
        return web.json_response({"ok": False, "error": "legacy-unsupported"}, status=409)
    body = await _trust_json(request)
    if body is None:
        return web.json_response({"ok": False, "error": "bad-request"}, status=400)
    vid = _callback_id(body)
    if not vid:
        return web.json_response({"ok": False, "error": "voicemail_id required"}, status=400)
    store = ensure_runtime(request.app)
    result = store.request_callback(vid)
    if result is None:
        _log_safe(f"callback request id={vid} missing")
        return web.json_response({"ok": False, "error": "not-found"}, status=404)
    item = result["item"]
    created = bool(result["created"])
    _log_safe(
        f"callback request id={vid} from={item.get('caller') or item.get('caller_pretty') or ''} "
        f"{'pending' if created else 'idempotent'}"
    )
    event_fired = False
    if created:
        payload = callback_event_data(item, str(item.get("callback_requested_at") or ""))
        status, _body = await ha_fire_event(_box(request.app).get("session"), CALLBACK_EVENT, payload)
        event_fired = 200 <= status < 300
        await _after_change(request.app)
    return web.json_response(
        {
            "ok": True,
            "voicemail_id": vid,
            "idempotent": not created,
            "event": CALLBACK_EVENT if event_fired else "",
            "event_fired": event_fired,
            "followup_state": inbox_store.effective_followup(item),
            **callback_view(item),
        }
    )


async def api_callback_status(request: web.Request) -> web.Response:
    """Set returned, failed, or cancelled after a human-approved call, or for a dry run.

    Does not dial. Pending is set only by request_callback.
    """
    denied = deny_mutation(request)
    if denied:
        return denied
    if legacy_enabled():
        return web.json_response({"ok": False, "error": "legacy-unsupported"}, status=409)
    body = await _trust_json(request)
    if body is None:
        return web.json_response({"ok": False, "error": "bad-request"}, status=400)
    vid = _callback_id(body)
    if not vid:
        return web.json_response({"ok": False, "error": "voicemail_id required"}, status=400)
    status_name = str(body.get("status") or "").strip().lower()
    if status_name not in inbox_store.CALLBACK_TERMINAL:
        return web.json_response({"ok": False, "error": "bad-status"}, status=400)
    note = re.sub(r"\s+", " ", call_summary.plain_text(body.get("note") or "")).strip()[:160]
    store = ensure_runtime(request.app)
    result = store.set_callback_status(vid, status_name, note)
    if result is None:
        _log_safe(f"callback status id={vid} missing")
        return web.json_response({"ok": False, "error": "not-found"}, status=404)
    if result.get("error"):
        code = str(result["error"])
        return web.json_response(
            {"ok": False, "error": code, "voicemail_id": vid, **callback_view(result.get("item") or {})},
            status=400 if code == "bad-status" else 409,
        )
    item = result["item"]
    changed = bool(result.get("changed"))
    _log_safe(
        f"callback status id={vid} from={item.get('caller') or ''} status={status_name} "
        f"changed={'yes' if changed else 'no'}"
    )
    if changed:
        await _after_change(request.app)
    return web.json_response(
        {
            "ok": True,
            "voicemail_id": vid,
            "idempotent": not changed,
            "followup_state": inbox_store.effective_followup(item),
            **callback_view(item),
        }
    )


def _followup_body(item: dict, *, idempotent: bool, event_fired: bool) -> dict:
    state = inbox_store.effective_followup(item)
    note = re.sub(r"\s+", " ", call_summary.plain_text(item.get("outcome_note") or "")).strip()[:280]
    actor = str(item.get("last_actor") or "")
    return {
        "ok": True,
        "voicemail_id": str(item.get("voicemail_id") or ""),
        "idempotent": idempotent,
        "event_fired": event_fired,
        "followup_state": state,
        "followup_due": str(item.get("followup_due") or "") if state == "snoozed" else "",
        "draft_id": str(item.get("draft_id") or ""),
        "call_ref": str(item.get("call_ref") or ""),
        "outcome_note": note,
        "last_actor": actor if actor in inbox_store.FOLLOWUP_ACTORS else "",
        "history": inbox_store.masked_history(item),
        **callback_view(item),
    }


async def api_followup(request: web.Request) -> web.Response:
    """Allowlisted follow-up transition. Admin ingress only. Does not dial or send.

    Body: ``{"id"|"voicemail_id", "state", "snooze_until"?}``. Optional
    ``actor`` (bryson|agent), ``number``, ``purpose``, ``outcome_note``,
    ``call_ref``. URLs and scripts are rejected.
    """
    denied = deny_mutation(request)
    if denied:
        return denied
    if legacy_enabled():
        return web.json_response({"ok": False, "error": "legacy-unsupported"}, status=409)
    body = await _trust_json(request)
    if body is None:
        return web.json_response({"ok": False, "error": "bad-request"}, status=400)
    for value in body.values():
        if isinstance(value, str) and inbox_store._UNSAFE_TEXT.search(value):
            return web.json_response({"ok": False, "error": "bad-field"}, status=400)
    vid = str(body.get("id") or body.get("voicemail_id") or "").strip()[:80]
    if not vid:
        return web.json_response({"ok": False, "error": "voicemail_id required"}, status=400)
    state = str(body.get("state") or "").strip().lower()
    actor = str(body.get("actor") or "bryson").strip().lower()
    store = ensure_runtime(request.app)
    result = store.transition_followup(
        vid,
        state,
        snooze_until=str(body.get("snooze_until") or "").strip(),
        actor=actor,
        number=str(body.get("number") or ""),
        purpose=str(body.get("purpose") or ""),
        outcome_note=re.sub(r"\s+", " ", call_summary.plain_text(body.get("outcome_note") or "")).strip()[:280],
        call_ref=str(body.get("call_ref") or "").strip(),
        draft_id=str(body.get("draft_id") or "").strip(),
    )
    if result is None:
        return web.json_response({"ok": False, "error": "not-found"}, status=404)
    if result.get("error"):
        code = str(result["error"])
        status = 400 if code.startswith("bad-") else 409
        return web.json_response(
            {"ok": False, "error": code, "voicemail_id": vid, **callback_view(result.get("item") or {})},
            status=status,
        )
    item = result["item"]
    event_fired = False
    if result.get("fire_event"):
        payload = callback_event_data(item, str(item.get("callback_requested_at") or ""))
        status, _body = await ha_fire_event(_box(request.app).get("session"), CALLBACK_EVENT, payload)
        event_fired = 200 <= status < 300
    if result.get("changed"):
        await _after_change(request.app)
    _log_safe(
        f"followup id={vid} from={item.get('caller') or ''} state={item.get('followup_state') or ''} "
        f"changed={'yes' if result.get('changed') else 'no'}"
    )
    return web.json_response(_followup_body(item, idempotent=not result.get("changed"), event_fired=event_fired))


async def api_callback_requests(request: web.Request) -> web.Response:
    """GET queued and pending callbacks. Metadata only: no transcript, no full number.

    Same read gate as the inbox. This route does not dial, send, or change state.
    POST /api/callback_status stays the only callback_status route.
    """
    denied = deny_sensitive_read(request)
    if denied:
        return denied
    if legacy_enabled():
        return web.json_response({"ok": False, "error": "legacy-unsupported", "count": 0, "callbacks": []}, status=409)
    store = ensure_runtime(request.app)
    rows = [inbox_store.callback_queue_row(item) for item in store.list_items() if inbox_store.in_callback_queue(item)]
    return web.json_response(
        {
            "ok": True,
            "v": VERSION,
            "count": len(rows),
            "quiet": call_summary.quiet_status(),
            "callbacks": rows,
        }
    )


async def api_play(request: web.Request) -> web.Response:
    denied = deny_mutation(request)
    if denied:
        return denied
    body = await request.json()
    call_id = inbox_store.safe_id(body.get("call_id") or "")
    if not call_id:
        return web.json_response({"ok": False, "error": "call_id required"}, status=400)
    if "media_player" in body and str(body.get("media_player") or "").strip() not in ("", MEDIA_PLAYER):
        return web.json_response(
            {
                "ok": False,
                "error": "media_player-not-overridable",
                "detail": "player is fixed in add-on options",
            },
            status=400,
        )
    if not MEDIA_PLAYER:
        return web.json_response(
            {
                "ok": False,
                "error": "media_player-not-configured",
                "detail": "set media_player to play on a speaker; the in-app player does not need one",
            },
            status=400,
        )
    if legacy_enabled():
        ext = "mp3"
        found = audio_file_for(call_id)
        if found:
            ext = found.suffix.lstrip(".")
        status, resp = await ha_call_service(
            _box(request.app)["session"],
            "script",
            "voicemail_play_audio",
            {"call_id": call_id, "media_player": MEDIA_PLAYER, "ext": ext},
        )
        return web.json_response(
            {"ok": status < 300, "status": status, "result": resp, "ext": ext},
            status=status if status >= 400 else 200,
        )
    store = ensure_runtime(request.app)
    item = store.find_by_call(call_id)
    content_id = media_source_for(item)
    if not content_id:
        return web.json_response(
            {
                "ok": False,
                "error": "speaker-needs-local-media",
                "detail": "in-app playback streams through CallCatch; a speaker needs the file under Media",
            },
            status=409,
        )
    ext = str((item or {}).get("audio_ext") or "wav")
    mime = {"wav": "audio/wav", "mp3": "audio/mpeg", "m4a": "audio/mp4", "ogg": "audio/ogg"}.get(ext, "audio/wav")
    status, resp = await ha_call_service(
        _box(request.app)["session"],
        "media_player",
        "play_media",
        {
            "entity_id": MEDIA_PLAYER,
            "media_content_id": content_id,
            "media_content_type": mime,
        },
    )
    return web.json_response(
        {"ok": status < 300, "status": status, "result": resp, "ext": ext},
        status=status if status >= 400 else 200,
    )


async def api_audio(request: web.Request) -> web.Response:
    denied = deny_sensitive_read(request)
    if denied:
        return denied
    call_id = inbox_store.safe_id(request.match_info.get("call_id", ""))
    if not call_id:
        return web.Response(status=404, text="audio not found")
    if not legacy_enabled():
        store = ensure_runtime(request.app)
        item = store.find_by_call(call_id)
        if item:
            path = store.audio_file(item)
            if path is None and item.get("recording_name"):
                path = ensure_capture(request.app)._safe_file(str(item.get("recording_name") or ""))
                if path is not None and not path.is_file():
                    path = None
            if path is not None:
                return web.FileResponse(
                    path,
                    headers={"Content-Type": _content_type(path), "Cache-Control": "private, no-store"},
                )
            file_id = str(item.get("drive_audio_id") or "")
            client = _box(request.app).get("drive_client")
            if file_id and client is not None:
                try:
                    data = await client.download(file_id)
                except drive_backend.DriveError:
                    return web.Response(status=502, text="audio unavailable")
                ext = str(item.get("audio_ext") or "wav")
                mime = {"wav": "audio/wav", "mp3": "audio/mpeg", "m4a": "audio/mp4", "ogg": "audio/ogg"}.get(
                    ext, "application/octet-stream"
                )
                return web.Response(
                    body=data,
                    content_type=mime,
                    headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"},
                )
    path = audio_file_for(call_id)
    if path is None:
        return web.Response(status=404, text="audio not found")
    return web.FileResponse(
        path,
        headers={"Content-Type": _content_type(path), "Cache-Control": "private, no-store"},
    )


async def _read_ingest(request: web.Request) -> tuple[dict, bytes, str]:
    ctype = (request.content_type or "").lower()
    if ctype == "application/json":
        body = await request.json()
        if not isinstance(body, dict):
            raise ValueError("bad-payload")
        audio = inbox_store.decode_audio_b64(body.get("audio_base64"), AUDIO_LIMIT)
        hinted = str(body.get("audio_ext") or "")
        return body, audio, hinted
    if ctype.startswith("multipart/"):
        reader = await request.multipart()
        body: dict = {}
        audio = b""
        hinted = ""
        while True:
            part = await reader.next()
            if part is None:
                break
            if part.name in ("metadata", "json"):
                parsed = json.loads(await part.read())
                if not isinstance(parsed, dict):
                    raise ValueError("bad-payload")
                body = parsed
            elif part.name == "audio":
                audio = await part.read()
                if len(audio) > AUDIO_LIMIT:
                    raise ValueError("audio-too-large")
                hinted = pathlib.Path(part.filename or "").suffix
        return body, audio, hinted
    raise ValueError("unsupported-type")


async def api_ingest(request: web.Request) -> web.Response:
    """Bearer-authenticated inbox write for CallCatch Voice on the add-on network.

    The Authorization bearer is checked before the body is read. A JSON token
    field is not a credential. Parse failures are a generic 400.
    """
    denied = deny_client(request)
    if denied:
        return denied
    if not INGEST_TOKEN:
        return web.json_response({"ok": False, "error": "ingest-disabled"}, status=503)
    if not token_ok(bearer_header(request), INGEST_TOKEN):
        log.warning("ingest unauthorized")
        return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
    try:
        body, audio, hinted = await _read_ingest(request)
        item = inbox_store.item_from_payload(body)
    except Exception:
        log.warning("ingest rejected")
        return web.json_response({"ok": False, "error": "bad-request"}, status=400)
    if not audio:
        mirrored = legacy_import.read_mirrored_audio(item, mirror_dirs())
        if mirrored:
            audio = mirrored
            hinted = "wav"
    ext = inbox_store.guess_ext(audio, hinted) if audio else "wav"
    store = ensure_runtime(request.app)
    queue = _box(request.app).get("drive_queue")
    item["source"] = "ingest"
    item["drive_status"] = "pending" if queue is not None else "local"
    saved = store.upsert(item, audio=audio or None, ext=ext, preserve_heard=True)
    if queue is not None:
        queue.enqueue_upload(saved["voicemail_id"])
    await _after_change(request.app)
    log.info(
        "ingest id=%s audio=%s",
        saved.get("voicemail_id"),
        "yes" if saved.get("has_audio") else "no",
    )
    return web.json_response(
        {
            "ok": True,
            "voicemail_id": saved.get("voicemail_id"),
            "call_id": saved.get("call_id"),
            "has_audio": bool(saved.get("has_audio")),
        }
    )


# --------------------------------------------------------------------------
# HA event bus: notification buttons fire `callcatch_command`.
# mark_heard and request_callback are accepted. request_callback queues only.
# CallCatch listens on the Supervisor Core websocket with SUPERVISOR_TOKEN.
# No other add-on calls this App, and no new port is opened.
# --------------------------------------------------------------------------

COMMAND_EVENT = "callcatch_command"
NOTIFICATION_ACTION_EVENT = "mobile_app_notification_action"
_HANDLED_ACTION_RE = re.compile(r"^" + notify_render.HANDLED_ACTION_PREFIX + r"(CC-[A-Z0-9]{5})$")
CORE_WS_URL = os.environ.get("VM_CORE_WS", "ws://supervisor/core/websocket")


def _truthy(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value)


async def handle_command(app: web.Application, data: Any) -> dict:
    """Apply one callcatch_command. mark_heard and request_callback only.

    request_callback records a pending queue row and fires the masked
    callcatch_callback_requested event. It does not dial.
    """
    if not isinstance(data, dict) or data.get("cmd") not in ("mark_heard", "request_callback"):
        return {"ok": False, "error": "unknown-cmd"}
    cmd = str(data.get("cmd"))
    vid = inbox_store.safe_id(data.get("voicemail_id") or "")
    if not vid:
        return {"ok": False, "error": "voicemail_id required"}
    if _truthy(data.get("dry_run")):
        log.info("command dry_run %s (no change)", cmd)
        return {"ok": True, "dry_run": True}
    if cmd == "mark_heard":
        if legacy_enabled():
            status, _ = await ha_call_service(
                _box(app)["session"], "pyscript", "inbound_voicemail_mark_heard", {"voicemail_id": vid}
            )
            return {"ok": status < 300, "status": status}
        store = ensure_runtime(app)
        if not store.mark_heard(voicemail_id=vid):
            return {"ok": False, "error": "not-found"}
        await _after_change(app)
        return {"ok": True}
    if legacy_enabled():
        return {"ok": False, "error": "legacy-unsupported"}
    store = ensure_runtime(app)
    result = store.request_callback(vid)
    if result is None:
        return {"ok": False, "error": "not-found"}
    event_fired = False
    if result["created"]:
        item = result["item"]
        payload = callback_event_data(item, str(item.get("callback_requested_at") or ""))
        status, _body = await ha_fire_event(_box(app).get("session"), CALLBACK_EVENT, payload)
        event_fired = 200 <= status < 300
        await _after_change(app)
    return {"ok": True, "idempotent": not result["created"], "event_fired": event_fired}


async def handle_notification_action(app: web.Application, data: Any) -> dict:
    """0.9.3: the Companion "Mark handled" button.  Only CALLCATCH_HANDLED_CC-XXXXX
    is acted on; every other app's notification action is ignored silently."""
    action = str((data or {}).get("action") or "") if isinstance(data, dict) else ""
    m = _HANDLED_ACTION_RE.fullmatch(action)
    if not m:
        return {"ok": False, "ignored": True}
    ref = m.group(1)
    vid = reminders.vid_for(ref)
    if legacy_enabled() or not vid:
        return {"ok": False, "error": "unsupported"}
    store = ensure_runtime(app)
    result = store.mark_handled(vid)
    if result is None:
        log.info("notification action handled ref=%s not-found", ref)
        return {"ok": False, "error": "not-found"}
    await _after_change(app)
    _box(app)["reminder_tick_at"] = None  # clear the notification and badge now
    await reminder_tick(app)
    log.info("notification action handled ref=%s changed=%s", ref, result.get("changed"))
    return {"ok": True, "changed": bool(result.get("changed"))}


async def push_raw(app: web.Application, payload: dict) -> bool:
    """One Companion notify call (badge, clear or reminder).  True on 2xx."""
    session = _box(app).get("session")
    if session is None or not notify_send.NOTIFY_RE.fullmatch(PUSH_SERVICE or ""):
        return False
    data = {k: v for k, v in payload.items() if k in ("title", "message", "data")}
    try:
        status, _body = await ha_call_service(session, "notify", PUSH_SERVICE, data)
    except Exception as exc:  # noqa: BLE001
        log.warning("push raw %s", type(exc).__name__)
        return False
    return 200 <= int(status or 0) < 300


def ensure_reminders(app: web.Application) -> reminders.ReminderState:
    box = _box(app)
    state = box.get("reminder_state")
    if state is None:
        state = reminders.ReminderState(data_dir() / "reminders.json")
        box["reminder_state"] = state
    return state


REMINDER_TICK_S = 60


async def reminder_tick(app: web.Application) -> list[dict]:
    """0.9.3: badge, reminder and clear pushes.  Same dry-run gate as every
    other CallCatch push; state advances only when every send went through."""
    box = _box(app)
    loop_now = asyncio.get_running_loop().time()
    last = box.get("reminder_tick_at")
    if last is not None and loop_now - float(last) < REMINDER_TICK_S:
        return []
    box["reminder_tick_at"] = loop_now
    if legacy_enabled() or not notify_send.NOTIFY_RE.fullmatch(PUSH_SERVICE or ""):
        return []
    if await notify_gate(app) != "send":
        return []
    state = ensure_reminders(app)
    now_ts = notify_outbox.now_ts()
    data = state.load(now_ts)
    items = ensure_runtime(app).list_items()
    actions = reminders.plan(data, items, now_ts)
    if not actions:
        return []
    calls, _outbox = ensure_agent(app)
    badge = data.get("badge")
    ok_all = True
    for act in actions:
        if act["kind"] == "badge":
            ok = await push_raw(app, notify_render.badge_command(act["count"]))
        elif act["kind"] == "clear":
            ok = await push_raw(app, notify_render.clear_command(act["ref"]))
        else:
            row = calls.by_ref(act["ref"]) or {"ref": act["ref"], "fields": {}}
            ok = await push_raw(app, notify_render.push(row, reminder=act["n"], badge=badge))
        log.info("reminder %s ref=%s ok=%s", act["kind"], act.get("ref", "-"), ok)
        ok_all = ok_all and ok
    if ok_all:
        state.save(data)
    else:
        # L-1 (SA 2026-12-14): after a partial send failure retry in ~5 min, not 60 s.
        box["reminder_tick_at"] = loop_now + 4 * REMINDER_TICK_S
    return actions


SENSOR_CHECK_S = 60


async def sensor_self_heal(app: web.Application) -> bool:
    """0.9.3: republish when the sensor is missing or another writer (the retired
    pyscript inbox) overwrote it.  True when a republish was queued."""
    box = _box(app)
    loop_now = asyncio.get_running_loop().time()
    last = box.get("sensor_check_at")
    if last is not None and loop_now - float(last) < SENSOR_CHECK_S:
        return False
    box["sensor_check_at"] = loop_now
    if legacy_enabled() or not _in_ha() or box.get("session") is None:
        return False
    body = await read_entity_payload(app, SENSOR)
    attrs = (body or {}).get("attributes") if isinstance(body, dict) else None
    if isinstance(attrs, dict) and attrs.get("source") == "callcatch" and attrs.get("publisher") == VERSION:
        return False
    log.info("sensor self-heal: republishing %s", SENSOR)
    box["sensor_dirty"] = True
    return True


async def command_listener_once(app: web.Application, url: str, token: str) -> None:
    session: ClientSession = _box(app)["session"]
    async with session.ws_connect(url, heartbeat=30) as ws:
        first = await ws.receive_json()
        if first.get("type") != "auth_required":
            raise RuntimeError("unexpected-hello")
        await ws.send_json({"type": "auth", "access_token": token})
        auth = await ws.receive_json()
        if auth.get("type") != "auth_ok":
            raise RuntimeError("auth-failed")
        await ws.send_json({"id": 1, "type": "subscribe_events", "event_type": COMMAND_EVENT})
        await ws.send_json({"id": 2, "type": "subscribe_events", "event_type": NOTIFICATION_ACTION_EVENT})
        # A (re)connect usually means Home Assistant restarted: republish the sensor.
        _box(app)["sensor_dirty"] = True
        async for msg in ws:
            if msg.type != WSMsgType.TEXT:
                break
            try:
                frame = json.loads(msg.data)
            except ValueError:
                continue
            if frame.get("type") != "event":
                continue
            event = frame.get("event") or {}
            if event.get("event_type") == NOTIFICATION_ACTION_EVENT:
                await handle_notification_action(app, event.get("data"))
                continue
            result = await handle_command(app, event.get("data"))
            log.info("command %s ok=%s", (event.get("data") or {}).get("cmd"), result.get("ok"))


async def command_listener(app: web.Application) -> None:
    delay = 5
    while True:
        try:
            await command_listener_once(app, CORE_WS_URL, _supervisor_token())
            delay = 5
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            log.warning("command listener %s", type(exc).__name__)
            delay = min(delay * 2, 300)
        await asyncio.sleep(delay)


def _trust_ready() -> bool:
    return bool(VOICE_TRUST_BASE and VOICE_TRUST_TOKEN)


async def _voice_trust(app: web.Application, method: str, path: str, body: dict | None = None) -> web.Response:
    if not _trust_ready():
        return web.json_response({"ok": False, "error": "trust-not-configured"}, status=503)
    session: ClientSession | None = _box(app).get("session")
    if session is None:
        return web.json_response({"ok": False, "error": "not-ready"}, status=503)
    headers = {"Authorization": f"Bearer {VOICE_TRUST_TOKEN}"}
    try:
        async with session.request(
            method, VOICE_TRUST_BASE + path, json=body, headers=headers,
            timeout=ClientTimeout(total=10), allow_redirects=False,
        ) as resp:
            try:
                data = await resp.json(content_type=None)
            except ValueError:
                data = None
            status = resp.status
    except (ClientError, asyncio.TimeoutError) as exc:
        log.warning("voice trust %s %s", path, type(exc).__name__)
        return web.json_response({"ok": False, "error": "voice-unreachable"}, status=502)
    if not isinstance(data, dict):
        return web.json_response({"ok": False, "error": "voice-bad-response"}, status=502)
    if status >= 400:
        err = str(data.get("error") or "voice-error")[:40]
        return web.json_response({"ok": False, "error": err}, status=status if status in (400, 403, 404) else 502)
    return web.json_response(data)


async def _trust_json(request: web.Request) -> dict | None:
    try:
        body = await request.json()
    except (ValueError, UnicodeDecodeError):
        return None
    return body if isinstance(body, dict) else None


async def api_trust_get(request: web.Request) -> web.Response:
    # Full numbers: the same gate as mutations (HA ingress session only).
    denied = deny_mutation(request)
    if denied:
        return denied
    return await _voice_trust(request.app, "GET", "/api/trust")


async def api_trust_add(request: web.Request) -> web.Response:
    denied = deny_mutation(request)
    if denied:
        return denied
    body = await _trust_json(request)
    if body is None or body.get("list") not in ("allow", "block") or not digits(body.get("number")):
        return web.json_response({"ok": False, "error": "bad-request"}, status=400)
    payload = {"list": body["list"], "number": str(body.get("number"))[:32], "note": str(body.get("note") or "")[:80]}
    return await _voice_trust(request.app, "POST", "/api/trust/add", payload)


async def api_trust_remove(request: web.Request) -> web.Response:
    denied = deny_mutation(request)
    if denied:
        return denied
    body = await _trust_json(request)
    if body is None or body.get("list") not in ("allow", "block") or not digits(body.get("number")):
        return web.json_response({"ok": False, "error": "bad-request"}, status=400)
    payload = {"list": body["list"], "number": str(body.get("number"))[:32]}
    return await _voice_trust(request.app, "POST", "/api/trust/remove", payload)


# ---------------------------------------------------------------------------
# 0.7.0 phone agent routes (CallCatch Line on the Supervisor network only)
# ---------------------------------------------------------------------------
AGENT_BODY_MAX = 96 * 1024
_KEY_RE = re.compile(r"^[a-f0-9]{32,64}$")


def ensure_agent(app: web.Application) -> tuple[agent_calls.AgentCalls, notify_outbox.Outbox]:
    box = _box(app)
    calls = box.get("agent_calls")
    outbox = box.get("outbox")
    if calls is None:
        calls = agent_calls.AgentCalls(data_dir() / "agent_calls.json")
        box["agent_calls"] = calls
    if outbox is None:
        outbox = notify_outbox.Outbox(data_dir() / "notify_outbox.json")
        box["outbox"] = outbox
    return calls, outbox


def agent_diag(app: web.Application) -> dict:
    calls, outbox = ensure_agent(app)
    states: dict[str, int] = {}
    for row in calls.all():
        st = str(row.get("state") or "")
        states[st] = states.get(st, 0) + 1
    return {
        "configured": bool(AGENT_TOKEN),
        "calls": states,
        "outbox": outbox.counts(),
        "outbox_dead": outbox.dead_jobs(),  # 0.9.10: when and why each dead job failed
        "notices_expired": outbox.counts()["expired"],
        "mail_backend": MAIL_BACKEND,
        "mail_ready": mail_ready(),
        "push_ready": bool(notify_send.NOTIFY_RE.fullmatch(PUSH_SERVICE or "")),
        "hook_expected": HOOK_EXPECTED,
        "inactivity_s": AGENT_INACTIVITY_S,
        "timeout_notify_per_day": TIMEOUT_NOTIFY_PER_DAY,
        "notify_dry_run_entity": NOTIFY_DRY_RUN_ENTITY,
        "email_full_number": EMAIL_FULL_NUMBER,
        "freebusy_calendars": len(FREEBUSY_CALENDARS),
        "recordings": ensure_capture(app).counts(),
        "telnyx_delete_remote": TELNYX_DELETE,
        "stt_configured": bool(XAI_API_KEY),
        "capture_on": CAPTURE_ON,
        "telnyx_connections": len(TELNYX_CONNECTION_IDS),
        "recordings_skipped": ensure_capture(app).skipped,
    }


def mail_ready() -> bool:
    """AgentMail route with a Proton recipient and an allowlisted sender.

    A filled-in inbox that is not on the sender allowlist is not ready.
    """
    if MAIL_BACKEND == "smtp":
        return bool(MAIL_TO) and not SMTP.problem()
    return (
        MAIL_BACKEND == "agentmail"
        and bool(MAIL_TO and AGENTMAIL_INBOX and AGENTMAIL_API_KEY)
        and notify_send.sender_allowed(AGENTMAIL_INBOX)
    )


def sender_domain_view(app: web.Application) -> dict:
    """Public domain-setup status for /api/diag. Never includes the API key."""
    snap = _box(app).get("sender_domain_status")
    if isinstance(snap, dict):
        return sender_domain.sanitize(snap, AGENTMAIL_API_KEY)
    if not SENDER_DOMAIN_SETUP:
        return sender_domain.sanitize(sender_domain.status_off(), AGENTMAIL_API_KEY)
    if not AGENTMAIL_API_KEY:
        return sender_domain.sanitize(sender_domain.status_no_key(), "")
    return sender_domain.sanitize(sender_domain.status_pending(), AGENTMAIL_API_KEY)


def _log_sender_domain(snap: dict) -> None:
    log.info(
        "sender-domain state=%s domain_status=%s inbox=%s code=%s records=%s",
        snap.get("state"), snap.get("domain_status"), snap.get("inbox"), snap.get("code"),
        len(snap.get("records") or []),
    )
    for rec in snap.get("records") or []:
        log.info(
            "sender-domain record type=%s name=%s priority=%s status=%s",
            rec.get("type"), rec.get("name"), rec.get("priority"), rec.get("status"),
        )


async def sender_domain_loop(app: web.Application) -> None:
    """Retry until the pinned inbox exists. Each pass is safe to run again."""
    delay = 30
    try:
        while True:
            if not AGENTMAIL_API_KEY:
                snap = sender_domain.sanitize(sender_domain.status_no_key(), "")
                _box(app)["sender_domain_status"] = snap
                log.warning("sender-domain setup skipped: agentmail_api_key is blank")
                return
            session = _box(app).get("session")
            if session is None:
                log.warning("sender-domain setup skipped: no-session")
                return
            try:
                raw = await sender_domain.ensure_sender_domain(session, AGENTMAIL_API_KEY)
            except Exception as exc:  # noqa: BLE001 - type name only; the message can echo the key
                log.warning("sender-domain %s", type(exc).__name__)
                raw = sender_domain.status_error(type(exc).__name__.lower())
            snap = sender_domain.sanitize(raw, AGENTMAIL_API_KEY)
            _box(app)["sender_domain_status"] = snap
            _log_sender_domain(snap)
            if snap.get("state") == "ready":
                return
            await asyncio.sleep(delay)
            delay = min(delay * 2, 900)
    except asyncio.CancelledError:
        return


def build_senders(app: web.Application) -> dict:
    def session():
        return _box(app).get("session")

    senders: dict = {}
    if mail_ready() and MAIL_BACKEND == "smtp":
        # Proton only; the GDIT notice has its own relay sender below.
        senders["email"] = smtp_send.smtp_sender(SMTP, MAIL_TO)
    elif mail_ready():
        senders["email"] = notify_send.agentmail_sender(session, AGENTMAIL_INBOX, AGENTMAIL_API_KEY, MAIL_TO)
    if GDIT_WORK_COPY:
        # 0.9.6: the work notice goes only through the Mac mini Proton relay.  The sender is
        # built even while the relay is not configured: it then answers "relay-not-configured"
        # (retryable), the job waits in the queue, and the 15-minute stale rule drops it.
        # There is no fallback route.
        async def presence_check():
            return await read_work_presence(app)

        senders["gdit"] = gdit_relay.relay_sender(session, GDIT_RELAY, presence_check=presence_check)
    if notify_send.NOTIFY_RE.fullmatch(PUSH_SERVICE or ""):
        async def call_service(domain, service, data):
            sess = session()
            if sess is None:
                return 0, None
            return await ha_call_service(sess, domain, service, data)

        senders["push"] = notify_send.push_sender(call_service, PUSH_SERVICE)
    return senders


def deny_agent(request: web.Request) -> web.Response | None:
    """Supervisor-network peer + the agent bearer.  Ingress sessions and the
    ingest token are not accepted here."""
    denied = deny_client(request)
    if denied:
        return denied
    if not AGENT_TOKEN:
        return web.json_response({"ok": False, "error": "agent-disabled"}, status=503)
    if not token_ok(bearer_header(request), AGENT_TOKEN):
        log.warning("agent unauthorized")
        return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
    return None


async def _agent_json(request: web.Request) -> dict | None:
    if request.content_length is not None and request.content_length > AGENT_BODY_MAX:
        return None
    buf = bytearray()
    try:
        while True:  # loop: one read() returns only what is buffered (chunked bodies)
            chunk = await request.content.read(AGENT_BODY_MAX + 1 - len(buf))
            if not chunk:
                break
            buf += chunk
            if len(buf) > AGENT_BODY_MAX:
                return None
    except Exception:  # noqa: BLE001
        return None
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


def gdit_stale_alert_code(last_code: Any) -> str:
    """0.9.8 (SA L-A): an aged-out GDIT job that was never attempted has no code; report it as stale."""
    code = str(last_code or "").strip().lower()
    return code if code else "stale"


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
        await gdit_failure_alert(app, str(job.get("ref") or ""), gdit_stale_alert_code(job.get("last_code")))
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
    try:
        cutoff = inbox_store.load_or_create_badge_cutoff(data_dir())
        log.info("badge cutoff fixed at %s (calls before it stay older)", cutoff.isoformat())
    except Exception as exc:  # noqa: BLE001 - never block startup
        log.warning("badge cutoff not loaded: %s", type(exc).__name__)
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


# --------------------------------------------------------------------------
# 0.9.9: admin-only test sends (Phase B checks), one fixed PII-free message per call.
# --------------------------------------------------------------------------

TEST_SEND_KINDS = ("email", "gdit")
TEST_SEND_INTERVAL_S = 600
TEST_SEND_FILE = "test_send_limits.json"
TEST_GDIT_CALLBACK = "+15555550100"  # reserved 555-01xx test number; (000) is refused by the shape check
_TEST_SEND_LOCK = asyncio.Lock()


def _test_limits_path() -> pathlib.Path:
    return data_dir() / TEST_SEND_FILE


class TestLimitStateBad(Exception):
    """The rate-limit file exists but cannot be trusted."""


def _test_limits_read() -> dict:
    """{} when the file does not exist yet.  Raises TestLimitStateBad when it exists but is
    unreadable, not a JSON object, or holds a value that is not a finite non-negative number."""
    import math

    path = _test_limits_path()
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeDecodeError) as exc:
        raise TestLimitStateBad() from exc
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise TestLimitStateBad() from exc
    if not isinstance(data, dict):
        raise TestLimitStateBad()
    for key, value in data.items():
        if key not in TEST_SEND_KINDS or isinstance(value, bool) or not isinstance(value, (int, float)):
            raise TestLimitStateBad()
        if not math.isfinite(value) or value < 0:
            raise TestLimitStateBad()
    return data


def test_email_payload() -> dict:
    text = "CallCatch TEST\n\nThis is a test of the CallCatch email route. No call was received."
    return {
        "to": [MAIL_TO] if MAIL_TO else [],
        "subject": "CallCatch TEST",
        "text": text,
        "html": "<p>CallCatch TEST</p><p>This is a test of the CallCatch email route. No call was received.</p>",
        "category": notify_send.CATEGORY,
    }


def test_gdit_ref(now: float) -> str:
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
    n = int(now)
    out = ""
    for _ in range(4):
        out = alphabet[n % 36] + out
        n //= 36
    return "CC-T" + out


def test_gdit_payload(now: float) -> tuple[str, dict]:
    ref = test_gdit_ref(now)
    row = {"ref": ref, "created_at": now, "fields": {"callback_number": TEST_GDIT_CALLBACK}}
    return ref, notify_render.gdit_email(row, test=True)


async def api_test_send(request: web.Request) -> web.Response:
    """POST /api/test_send {"kind": "email"|"gdit"}.  Same admin gate as /api/clear_one.

    email: one "CallCatch TEST" message to mail_to, only through the smtp backend.
    gdit: one TEST: notice in the fixed GDIT shape through the Mac mini relay; refused while
    gdit_work_copy is off.  The Work-zone gate is skipped for this admin test only.  One per kind per 10 minutes.
    Logs carry the kind and a code only."""
    import time

    denied = deny_mutation(request) or deny_fetch_site_required(request)
    if denied:
        return denied
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = None
    kind = body.get("kind") if isinstance(body, dict) else None
    if kind not in TEST_SEND_KINDS:
        return web.json_response({"ok": False, "error": "kind must be email or gdit"}, status=400)

    def reply(status: int, ok: bool, code: str, **extra: Any) -> web.Response:
        log.info("test_send kind=%s code=%s", kind, code)
        return web.json_response({"ok": ok, "kind": kind, "code": code, **extra}, status=status)

    if kind == "email":
        if MAIL_BACKEND != "smtp":
            return reply(409, False, "backend-not-smtp")
        if not mail_ready():
            return reply(503, False, SMTP.problem() or "mail-not-ready")
    else:
        if not GDIT_WORK_COPY:
            return reply(409, False, "gdit-disabled")
    # L-1: the admin test obeys the notify dry-run/hold switch like every other send.
    if await notify_gate(request.app) != "send":
        return reply(409, False, "notify-held")

    async with _TEST_SEND_LOCK:
        now = time.time()
        try:
            limits = _test_limits_read()
        except TestLimitStateBad:
            return reply(409, False, "rate-limit-state-bad")
        last = float(limits.get(kind) or 0)
        if now - last < TEST_SEND_INTERVAL_S:
            return reply(429, False, "rate-limited", retry_after_s=int(TEST_SEND_INTERVAL_S - (now - last)))
        limits[kind] = now
        _test_limits_path().parent.mkdir(parents=True, exist_ok=True)
        inbox_store.atomic_write_bytes(_test_limits_path(), json.dumps(limits).encode("utf-8"))
        try:
            os.chmod(_test_limits_path(), 0o600)
        except OSError:
            pass

        if kind == "email":
            sender = smtp_send.smtp_sender(SMTP, MAIL_TO)
            ok, code, _retry = await sender({"ref": "", "payload": test_email_payload()})
            return reply(200 if ok else 502, ok, code)

        ref, payload = test_gdit_payload(now)
        # Admin test: skip only the Work-zone gate (decision 2026-12-15 20:48 ET).
        sender = gdit_relay.relay_sender(lambda: _box(request.app).get("session"), GDIT_RELAY,
                                         presence_check=None, ignore_work_zone=True)
        ok, code, _retry = await sender({"ref": ref, "created_at": now, "payload": payload})
        return reply(200 if ok else 502, ok, code, ref=ref)


def make_app() -> web.Application:
    app = web.Application(client_max_size=40 * 1024 * 1024, middlewares=[security_headers])
    app[RT] = {}
    app.router.add_get("/api/health", api_health)
    app.router.add_get("/api/diag", api_diag)
    app.router.add_get("/api/voicemails", api_voicemails)
    app.router.add_post("/api/ingest", api_ingest)
    app.router.add_post("/api/clear_one", api_clear_one)
    app.router.add_post("/api/test_send", api_test_send)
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
