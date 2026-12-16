"""Post-call structured summary: caller name, reason, callback number, urgency.

Two sources, both keyless inside this add-on:

* ``voice``: CallCatch Voice may send a ``summary`` object with the ingest
  payload (its own xAI session already produced it). It is never trusted as is:
  every field is length-capped and cleaned, urgency must be one of three
  values, and a callback number is kept only when its digits are the caller's
  number or are actually spoken in the transcript (no invented numbers).
* ``local``: a deterministic extractor over the transcript, used when no
  summary was sent and for rows saved before 0.3.7. No network, no model.

Nothing here is specific to one household. Numbers shown outside the
admin-only panel (sensor attributes, push notifications) go through
``mask_number`` / ``mask_phone_runs``, the same ``•••1234`` masking the
pyscript sensor and its notifications already use.
"""
from __future__ import annotations

import re
import unicodedata
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

URGENCY = ("low", "normal", "urgent")
NAME_MAX = 60
REASON_MAX = 160
FALLBACK_MAX = 140

_SPEAKER = re.compile(r"^\s*(house|assistant|agent|caller)\s*:\s*(.*)$", re.I)
# Between digits: up to 8 non-alphanumeric characters (any dash, minus,
# bullet, dot, comma, quotes, spaces...), or one short letter token such as
# "x", "and", "then" or markup residue like "b/b". 7+ digits make a phone run.
# Whitespace is collapsed and digits are normalized to ASCII first.
_SEP = r"(?:[\W_]{0,8}|(?:[\W_]{0,4}[^\W\d_]{1,4}){1,2}[\W_]{0,4})"
# 0.9.10: a "(" right before the number ("(410) 555-0142") belongs to it and is
# masked with it, so the display form adds only one "(": "(•••) •••-0142".
PHONE_RUN_RE = re.compile(r"\(?\+?\d(?:" + _SEP + r"\d){6,}")
# Callback detection stays strict (spoken numbers with plain separators).
SPOKEN_RUN_RE = re.compile(r"\+?\d(?:[^\w]{0,3}\d|_{1,3}\d){6,}(?:\s*(?:x|ext\.?)\s*\d+)?", re.I)
# Number-like tokens (digits mixed with O/o/I/l and punctuation only).
# Matched as maximal runs only (linear); token boundaries are resolved in
# Python, see _fix_lookalikes. The old nested-star form was O(n^2) (ReDoS).
_LOOKALIKE_CHARS = "0123456789OoIl().-+/"
_LOOKALIKE_RUN = re.compile(r"[\dOoIl().\-+/]+")
# Display text is capped before any masking regex runs (ReDoS guard). Every
# caller truncates its output to <= 160 chars, so nothing past this is shown.
MASK_MAX = 2000
# Name / reason / urgency only need the start of the message.
EXTRACT_MAX = 4000
EXT_SPLIT_RE = re.compile(r"\s*(?:x|ext\.?)\s*\d+$", re.I)

_NAME_PATTERNS = (
    re.compile(r"\bmy name is\s+([A-Z][\w'’.-]{0,30}(?:\s+(?:[A-Z][\w'’.-]{0,30}|&|and|of)){0,4})"),
    re.compile(r"\b(?:this is|it'?s|it is)\s+([A-Z][\w'’.-]{0,30}(?:\s+(?:[A-Z][\w'’.-]{0,30}|&|and|of)){0,4})(?=\s+(?:from|with|calling|at|here)\b|[,.!?]|$)"),
    re.compile(r"\b([A-Z][\w'’.-]{0,30}(?:\s+[A-Z][\w'’.-]{0,30}){0,2})\s+(?:here|calling)\b"),
)
_NOT_NAMES = {
    "i", "hi", "hey", "hello", "yes", "yeah", "no", "ok", "okay", "just", "so", "um", "uh",
    "the", "a", "an", "this", "that", "me", "us", "we", "you", "your", "about", "regarding",
    "calling", "a call", "sorry", "thanks", "thank", "good", "morning", "afternoon", "evening",
}
_REASON_PATTERNS = (
    re.compile(r"\b(?:calling|call|reaching out|following up|getting back to you)\s+(?:you\s+)?(?:about|regarding|re|on|to|because|for)\b\s*(.+)", re.I),
    re.compile(r"\b(?:wanted|need|needed|want|would like|i'?d like)\s+to\s+(.+)", re.I),
    re.compile(r"\b(?:this is (?:about|regarding))\s+(.+)", re.I),
)
_URGENT = re.compile(
    r"\b(urgent|urgently|emergency|asap|as soon as possible|right away|immediately|"
    r"right now|time[- ]sensitive|today if you can|before (?:tonight|end of day|5)|"
    r"leak(?:ing)?|flood(?:ing)?|fire|smoke|gas smell|smell gas|ambulance|hospital|"
    r"accident|police|locked out|no heat|no power|final notice)\b",
    re.I,
)
_LOW = re.compile(
    r"\b(no rush|no hurry|whenever you (?:get a chance|can)|no need to call(?: me)? back|"
    r"just (?:checking in|a reminder|wanted to say|letting you know|a heads[- ]up)|"
    r"not urgent|nothing urgent|fyi|at your convenience)\b",
    re.I,
)


_DROP_CATS = {"Cf", "Mn", "Me"}
# Invisible fillers that are not Cf/Mn: Hangul fillers, braille blank.
_FILLERS = {"\u115f", "\u1160", "\u3164", "\u2800", "\uffa0"}


def _norm_char(ch: str) -> str:
    if ch.isdigit() and not ch.isascii():
        try:
            return str(unicodedata.decimal(ch))
        except ValueError:
            return str(unicodedata.digit(ch, "")) or ch
    return ch


def strip_format(text: Any) -> str:
    """Drop Unicode Cf (zero-width, bidi, soft hyphen, BOM), Mn/Me combining
    marks (incl. U+034F and variation selectors) and invisible fillers, and
    map every Unicode digit (fullwidth, Arabic-Indic, ...) to ASCII. Runs
    before any masking so nothing can hide or disguise a number."""
    return "".join(
        _norm_char(ch)
        for ch in str(text or "")
        if ch not in _FILLERS and unicodedata.category(ch) not in _DROP_CATS
    )


_MD_LINK = re.compile(r"!?\[([^\]]*)\]\((?:[^()]|\([^()]*\))*\)")
_URL = re.compile(r"\b(?:https?|ftp|javascript|data|file):\S*|\bwww\.\S+", re.I)
_MARKUP = re.compile(r"[*_`~#|\[\]<>]")


def plain_text(text: Any) -> str:
    """Neutralize markup: Markdown links keep their label, URLs become
    "[link]", and emphasis/code/heading/HTML characters are removed."""
    s = strip_format(text)
    s = _MD_LINK.sub(lambda m: m.group(1), s)
    s = _URL.sub("(link)", s)
    s = re.sub(r"&(?:[a-z]+|#\d+);", " ", s, flags=re.I)
    return _MARKUP.sub("", s)


def digits(value: Any) -> str:
    return re.sub(r"\D", "", str(value or ""))


def mask_number(num: Any) -> str:
    """'+1 (555) 555-0199' -> '•••0199' (same as the pyscript sensor)."""
    s = str(num or "").strip()
    if not s:
        return ""
    d = digits(s)
    if len(d) < 4:
        return s if not d else "•••"
    return "•••" + d[-4:]


def _fix_lookalikes(text: str) -> str:
    """'54O-555-O177' / 'l-555-0177': inside a number-like token, letter O/o
    reads as 0 and I/l as 1. Tokens that also hold other letters are left.

    A token is a span of number-like characters with a digit, not touching a
    letter on either side (O/o/I/l count as letters at the edges). Resolved
    per maximal run in linear time."""
    table = str.maketrans("OoIl", "0011")

    def fix(m: re.Match) -> str:
        run, a, b, n = m.group(0), m.start(), m.end(), len(m.group(0))
        # Leftmost start not touching a letter, longest end not touching one.
        i = next((k for k in range(n) if not (text[a - 1].isalpha() if k == 0 and a > 0 else k > 0 and run[k - 1].isalpha())), n)
        e = next((k for k in range(n, 0, -1) if not (text[b].isalpha() if k == n and b < len(text) else k < n and run[k].isalpha())), 0)
        d = next((k for k in range(i, n) if run[k].isdigit()), n)
        if d >= e:
            return run
        tok = run[i:e]
        if sum(ch.isdigit() for ch in tok) >= 3:
            tok = tok.translate(table)
        return run[:i] + tok + run[e:]

    return _LOOKALIKE_RUN.sub(fix, text)


def _cap(text: str, limit: int) -> str:
    """Cut to ``limit`` chars without leaving half a number at the cut: a
    trailing partial digit run is dropped so it can never show unmasked."""
    if len(text) <= limit:
        return text
    cut = text[:limit]
    k = len(cut)
    while k > 0 and limit - k < 64 and (cut[k - 1].isdigit() or not cut[k - 1].isalnum()):
        k -= 1
    return cut[:k].rstrip() + "…"


def mask_phone_runs(text: Any) -> str:
    raw = str(text or "")[: MASK_MAX * 4]  # bound strip_format work first
    s = _cap(re.sub(r"\s+", " ", strip_format(raw)), MASK_MAX)
    s = _fix_lookalikes(s)

    def mask(m: re.Match) -> str:
        run = m.group(0)
        base = EXT_SPLIT_RE.sub("", run)
        # Drop an extension only when what is left is still a whole number.
        return mask_number(base if len(digits(base)) >= 7 else run)

    return PHONE_RUN_RE.sub(mask, s)


def pretty_number(d: str) -> str:
    if len(d) == 11 and d.startswith("1"):
        d = d[1:]
    if len(d) == 10:
        return f"({d[:3]}) {d[3:6]}-{d[6:]}"
    return d


# 0.9.3: display helpers.  Masked numbers read as (•••) •••-1234 and spoken or
# typed US numbers read as (XXX) XXX-XXXX.  Display only: stored rows, the
# sensor's machine fields and the mask itself are unchanged.
_MASK_DISPLAY_RE = re.compile(r"(?<![\d)])•••(\d{4})(?!\d)")
# One phone run on one line: digits with at most 3 separator characters
# between them (spaces, commas, dots, dashes, parentheses).  Bounded, so a
# hostile transcript cannot cause super-linear backtracking.
_DISPLAY_RUN_RE = re.compile(r"(?<![\w+])\+?\(?\d(?:[ ,.\-()]{0,3}\d){9,10}\)?(?![\w])")
DISPLAY_MAX = 60_000


def masked_display(text: Any) -> str:
    """'•••1234' -> '(•••) •••-1234' everywhere in text."""
    return _MASK_DISPLAY_RE.sub(lambda m: f"(•••) •••-{m.group(1)}", str(text or "")[:DISPLAY_MAX])


def masked_number_display(num: Any) -> str:
    """A number as '(•••) •••-1234', or "" when it has fewer than 4 digits."""
    d = digits(strip_format(num))
    return f"(•••) •••-{d[-4:]}" if len(d) >= 4 else ""


def full_number_display(*numbers: Any) -> str:
    """0.9.5: the first valid US number among numbers, as (XXX) XXX-XXXX, else "".

    For the GDIT notice only (and the HA admin view); every other surface keeps
    last-4.  Masked values, short values and non-NANP values give ""."""
    for num in numbers:
        d = digits(strip_format(num))
        if len(d) == 11 and d.startswith("1"):
            d = d[1:]
        if len(d) == 10 and d[0] not in "01" and d[3] not in "01":
            return pretty_number(d)
    return ""


def format_phone_runs(text: Any) -> str:
    """Every 10-digit US number (or 11 with a leading 1) in text as (XXX) XXX-XXXX.

    Handles spoken runs such as '4 1 0 5 5 5 0 1 4 2' and '410-555-0142'.  Runs
    that are not a valid NANP number are left as they are."""
    def fmt(m: re.Match) -> str:
        run = m.group(0)
        d = digits(run)
        if len(d) == 11 and d.startswith("1"):
            d = d[1:]
        if len(d) != 10 or d[0] in "01" or d[3] in "01":
            return run
        return pretty_number(d)

    return _DISPLAY_RUN_RE.sub(fmt, str(text or "")[:DISPLAY_MAX])


def _same_number(a: str, b: str) -> bool:
    if len(a) < 7 or len(b) < 7:
        return False
    return a[-10:] == b[-10:] if len(a) >= 10 and len(b) >= 10 else a[-7:] == b[-7:]


# Hangup header the ingest path prepends ("Caller: <number>" line, masked number,
# "When:", "Call ID:", "Source: CallCatch",
# "Duration: 14 seconds" / "Duration_s: 14.2", "TRANSCRIPT"). It is metadata,
# not speech: strip it from the front so reason/preview start with the caller.
_HEADER_SCAN = 1024  # header lives at the very front; never regex the whole body
_HEADER_MAX_TOKENS = 16
# Every quantifier is bounded so a hostile transcript cannot trigger
# super-linear backtracking (ReDoS). Matched with .match() at the front only.
_HEADER_HEAD = re.compile(
    r"(?:[•*·]{2,4}[ \t]{0,4}\d{2,4}\b"
    r"|Source:[ \t]{0,8}[^\s]{1,40}"
    r"|Caller:[ \t]{0,8}(?:\+?[\d().-][\d \t().-]{6,39}|[•*·]{2,4}\d{2,4}|Unknown)[ \t]{0,8}(?=\r?\n)"
    r"|(?:When|Call ID):[^\r\n]{0,120}(?=\r?\n)"
    r"|Duration(?:_s)?:[ \t]{0,8}[0-9.]{1,8}(?:[ \t]{0,4}(?:minutes?|seconds?|s)\b)?"
    r"(?:[ \t]{1,4}[0-9.]{1,8}[ \t]{0,4}(?:minutes?|seconds?|s)\b)?)"
    r"\s{0,8}",
    re.I,
)
_TRANSCRIPT_MARK = re.compile(r"TRANSCRIPT\b:?\s{0,8}", re.I)


def strip_header(text: Any) -> str:
    """Drop the leading hangup header only. Scans the first 1,024 chars, stops
    at the first non-header token, and stops after the TRANSCRIPT marker, so
    anything after the marker (e.g. a spoken "When: ...") is kept."""
    s = str(text or "")
    head, tail = s[:_HEADER_SCAN].lstrip(), s[_HEADER_SCAN:]
    for _ in range(_HEADER_MAX_TOKENS):
        m = _TRANSCRIPT_MARK.match(head)
        if m:
            head = head[m.end():]
            break
        m = _HEADER_HEAD.match(head)
        if not m or not m.end():
            break
        head = head[m.end():]
    return head + tail


def caller_text(transcript: Any) -> str:
    """Caller-side speech. Labelled transcripts keep only Caller lines (and
    unlabelled continuation lines that follow one); unlabelled text is all caller."""
    text = strip_header(transcript)
    lines = [ln for ln in re.split(r"\r\n|\n|\r", text) if ln.strip()]
    if not any(_SPEAKER.match(ln) for ln in lines):
        return " ".join(ln.strip() for ln in lines)
    out, keep = [], False
    for ln in lines:
        m = _SPEAKER.match(ln)
        if m:
            keep = m.group(1).lower() == "caller"
            if keep and m.group(2).strip():
                out.append(m.group(2).strip())
        elif keep:
            out.append(ln.strip())
    return " ".join(out)


def _clean(text: Any, limit: int) -> str:
    s = re.sub(r"[\x00-\x1f\x7f]", " ", plain_text(text))
    s = re.sub(r"\s+", " ", s).strip().strip("\"'")
    if len(s) > limit:
        s = s[: limit - 1].rstrip() + "…"
    return s


def _sentences(text: str) -> list[str]:
    return [s.strip() for s in re.split(r"(?<=[.!?])\s+", text) if s.strip()]


def _spoken_numbers(text: str) -> list[str]:
    found = []
    for m in SPOKEN_RUN_RE.finditer(text):
        d = digits(EXT_SPLIT_RE.sub("", m.group(0)))
        if 7 <= len(d) <= 15:
            found.append(d)
    return found


def extract_name(text: str) -> str:
    for pat in _NAME_PATTERNS:
        for m in pat.finditer(text):
            name = m.group(1).strip(" .,'’-")
            # Trim trailing connector words picked up by the greedy group.
            name = re.sub(r"\s+(?:and|of|&)$", "", name)
            if not name or name.lower() in _NOT_NAMES or name.split()[0].lower() in _NOT_NAMES:
                continue
            if any(ch.isdigit() for ch in name):
                continue
            return _clean(name, NAME_MAX)
    return ""


def extract_reason(text: str) -> str:
    sents = _sentences(text)
    for s in sents:
        for pat in _REASON_PATTERNS:
            m = pat.search(s)
            if m and len(m.group(1).strip()) > 3:
                r = m.group(1).strip().rstrip(".!?")
                return _clean(r[:1].upper() + r[1:], REASON_MAX)
    for s in sents:
        low = re.sub(r"^(hi|hey|hello|good (morning|afternoon|evening))\b[\s,!.]*", "", s.lower()).strip()
        if not low:
            continue
        if re.match(r"^(this is|my name is|it'?s|it is)\b", low) and len(low.split()) <= 6:
            continue
        return _clean(s.rstrip(".!?"), REASON_MAX)
    return ""


def extract_urgency(text: str) -> str:
    if _URGENT.search(text):
        return "urgent"
    if _LOW.search(text):
        return "low"
    return "normal"


def _callback(caller_digits: str, transcript_text: str, proposed: str = "") -> str:
    spoken = _spoken_numbers(transcript_text)
    pd = digits(strip_format(proposed))
    if pd:
        if not 7 <= len(pd) <= 15:
            return ""
        if _same_number(pd, caller_digits) or any(_same_number(pd, s) for s in spoken):
            return pd
        return ""  # never show a number nobody said
    for s in spoken:
        if not _same_number(s, caller_digits):
            return s  # a different number the caller asked us to use
    return caller_digits if valid_callback(caller_digits) else ""


def valid_callback(d: str) -> bool:
    return d.isdigit() and 7 <= len(d) <= 15


def extract_summary(transcript: Any, caller: Any = "") -> dict:
    transcript = strip_format(transcript)
    text = _cap(caller_text(transcript), EXTRACT_MAX)
    cd = digits(caller)
    if not text.strip():
        return {
            "name": "", "reason": "", "callback": _callback(cd, ""), "urgency": "normal", "source": "local",
        }
    return {
        "name": extract_name(text),
        "reason": _clean(mask_phone_runs(extract_reason(text)), REASON_MAX),
        "callback": _callback(cd, str(transcript or "")),
        "urgency": extract_urgency(text),
        "source": "local",
    }


def sanitize_summary(raw: Any, transcript: Any, caller: Any = "") -> dict | None:
    """Validate a summary sent by CallCatch Voice. None when unusable."""
    if not isinstance(raw, dict):
        return None
    name = _clean(raw.get("caller_name") or raw.get("name") or "", NAME_MAX)
    if any(ch.isdigit() for ch in name):
        name = ""
    reason = _clean(mask_phone_runs(plain_text(raw.get("reason") or "")), REASON_MAX)
    urgency = str(raw.get("urgency") or "").strip().lower()
    if urgency not in URGENCY:
        urgency = "normal"
    cb = _callback(digits(caller), strip_format(transcript), str(raw.get("callback") or raw.get("callback_number") or ""))
    if not (name or reason):
        return None
    return {"name": name, "reason": reason, "callback": cb, "urgency": urgency, "source": "voice"}


def summarize(body_summary: Any, transcript: Any, caller: Any = "") -> dict:
    return sanitize_summary(body_summary, transcript, caller) or extract_summary(transcript, caller)


def stored_or_extract(item: dict) -> dict:
    """Summary for a stored row: keep a valid saved one, else derive it."""
    saved = item.get("summary")
    transcript = item.get("transcript") or item.get("snippet") or ""
    caller = item.get("caller") or item.get("caller_pretty") or item.get("caller_display") or ""
    if item.get("source") == "phone_agent" and not (isinstance(saved, dict) and saved.get("urgency") in URGENCY):
        # Agent rows: the transcript is the agent's turn log and summary, so a
        # summary is never derived from it (audit L2).
        saved = {"urgency": "normal"}
    if isinstance(saved, dict) and saved.get("urgency") in URGENCY:
        return {
            "name": _clean(saved.get("name"), NAME_MAX),
            "reason": _clean(mask_phone_runs(plain_text(strip_header(saved.get("reason")))), REASON_MAX),
            "callback": cb if valid_callback(cb := digits(saved.get("callback"))) else "",
            "urgency": saved["urgency"],
            "source": saved.get("source") if saved.get("source") in ("voice", "local") else "local",
        }
    return extract_summary(transcript, caller)


def for_display(summary: dict) -> dict:
    """Admin-only panel view: full number, tap-to-call."""
    cb = summary.get("callback") or ""
    return dict(summary, callback_display=pretty_number(cb) if cb else "", callback_tel=f"tel:+{cb}" if len(cb) == 11 else (f"tel:{cb}" if cb else ""))


def for_sensor(summary: dict) -> dict:
    """Shared sensor / push fields: numbers masked like the existing notifications."""
    return {
        "summary_name": _clean(mask_phone_runs(plain_text(summary.get("name") or "")), NAME_MAX),
        "summary_reason": _clean(mask_phone_runs(plain_text(summary.get("reason") or "")), REASON_MAX),
        "summary_callback": mask_number(summary.get("callback") or ""),
        "urgency": summary.get("urgency") or "normal",
    }


def fallback_line(item: dict) -> str:
    """Push/logbook line for rows without a summary: the first transcript line,
    through the same strip_format + plain_text + mask_phone_runs path, so a
    lock-screen alert never shows more than the last 4 digits of a number.
    plain_text runs before masking so removed markup cannot join digit runs.
    Phone-agent rows get no fallback: their transcript is agent-written turn
    and summary text, which never goes to HA sensors or events (audit L2)."""
    if item.get("source") == "phone_agent":
        return ""
    raw = strip_header(strip_format(item.get("transcript") or item.get("snippet") or ""))
    line = next((ln for ln in re.split(r"\r\n|\n|\r", raw) if ln.strip()), "")
    return _clean(mask_phone_runs(plain_text(line)), FALLBACK_MAX)


def caller_label(item: dict) -> str:
    """Push title: a contact name stays, any number in it shows last 4 only."""
    title = _clean(mask_phone_runs(plain_text(item.get("caller_title") or "")), NAME_MAX)
    if title and not set(title) <= set("•0123456789+()-. "):
        return title
    num = item.get("caller") or item.get("caller_pretty") or ""
    return mask_number(strip_format(num)) if digits(strip_format(num)) else ""


# ---- 0.6.0 follow-up card, quiet hours, draft (no network, no model) ----

QUIET_TZ = "America/New_York"
QUIET_START = "00:00:00"
QUIET_END = "06:00:00"
QUIET_EXCEPTION = "urgent_known_contact"
MEDICAL_NOTE = "Check transcript"
HANGUP_SEC = 5

_MEDICAL = re.compile(
    r"\b(doctor|dr\.?|physician|clinic|hospital|pharmacy|prescription|"
    r"diagnos(?:is|ed|es)|symptom|patient|medical|mri|lab results?|"
    r"blood (?:test|work)|veterans?)\b",
    re.I,
)
_ASK_CALLBACK = re.compile(
    r"\b(call me back|please call|call back|give me a call|return my call|"
    r"callback|call me at|reach me at|call us back)\b",
    re.I,
)
_NO_CALLBACK = re.compile(r"\bno need to call(?: me)? back\b", re.I)
_NOT_A_CONTACT = {"unknown", "unknown caller", "private", "anonymous", "withheld"}


def _span(hay: str, needle: str) -> dict | None:
    """Exact slice of ``hay``. Blank when the needle is not present."""
    if not needle or not hay:
        return None
    idx = hay.lower().find(needle.lower())
    if idx < 0:
        return None
    end = idx + len(needle)
    return {"quote": hay[idx:end], "start": idx, "end": end}


def is_medical(transcript: Any) -> bool:
    return bool(_MEDICAL.search(caller_text(strip_format(transcript))))


def asks_for_callback(transcript: Any, caller: Any = "") -> bool:
    """True when the caller spoke a number or asked to be called back.

    A caller-id number alone is not a request. "No need to call back" wins.
    """
    base = strip_format(transcript)
    text = caller_text(base)
    if _NO_CALLBACK.search(text):
        return False
    # A number spoken in the message is a callback, including the caller's own.
    if _spoken_numbers(base):
        return True
    if _ASK_CALLBACK.search(text) and valid_callback(digits(caller)):
        return True
    return False


def is_hangup(item: dict) -> bool:
    """A connected call under 5 seconds. Missing duration is not a hangup."""
    try:
        duration = int(item.get("duration_sec") or 0)
    except (TypeError, ValueError):
        return False
    return 0 < duration < HANGUP_SEC


def known_contact(item: dict) -> bool:
    """Allow-list, or a stored title that is a name rather than a number."""
    if str(item.get("trust_verdict") or "") == "allow":
        return True
    title = str(item.get("caller_title") or "").strip()
    if not title or title.lower() in _NOT_A_CONTACT:
        return False
    if not re.search(r"[A-Za-z]", strip_format(title)):
        return False
    if set(_clean(title, NAME_MAX)) <= set("•0123456789+()-. "):
        return False
    return True


def alert_silent(item: dict) -> bool:
    """Hangup under 5s and spam stay out of actionable counts."""
    if str(item.get("trust_verdict") or "") == "blocked":
        return True
    if str(item.get("followup_state") or "") == "spam":
        return True
    return is_hangup(item)


def quiet_active(now: datetime | None = None) -> bool:
    """Midnight–06:00 America/New_York, end exclusive. Default from CoS."""
    zone = ZoneInfo(QUIET_TZ)
    clock = now or datetime.now(zone)
    if clock.tzinfo is None:
        clock = clock.replace(tzinfo=zone)
    else:
        clock = clock.astimezone(zone)
    seconds = clock.hour * 3600 + clock.minute * 60 + clock.second
    return 0 <= seconds < 6 * 3600


def quiet_status(now: datetime | None = None) -> dict:
    return {
        "tz": QUIET_TZ,
        "start": QUIET_START,
        "end": QUIET_END,
        "active": quiet_active(now),
        "exception": QUIET_EXCEPTION,
    }


def quiet_hold(item: dict, now: datetime | None = None) -> bool:
    """Hold alerts in quiet hours. Urgent calls from known contacts still pass."""
    if not quiet_active(now):
        return False
    summary = stored_or_extract(item)
    if summary.get("urgency") == "urgent" and known_contact(item):
        return False
    return True


def _reason_span(base: str) -> dict | None:
    text = caller_text(base)
    for sentence in _sentences(text):
        for pat in _REASON_PATTERNS:
            match = pat.search(sentence)
            if not match:
                continue
            fragment = match.group(1).strip().rstrip(".!?").strip()
            if len(fragment) <= 3:
                continue
            found = _span(base, fragment)
            if found:
                return found
    return None


def _callback_span(base: str, caller: Any) -> dict | None:
    cd = digits(caller)
    chosen = None
    for match in SPOKEN_RUN_RE.finditer(base):
        number = digits(EXT_SPLIT_RE.sub("", match.group(0)))
        if not valid_callback(number):
            continue
        span = {
            "quote": match.group(0),
            "start": match.start(),
            "end": match.end(),
            "digits": number,
        }
        if not _same_number(number, cd):
            return span
        if chosen is None:
            chosen = span
    return chosen


def _urgency_span(base: str) -> tuple[str, dict | None]:
    match = _URGENT.search(base)
    if match:
        return "urgent", {"quote": match.group(0), "start": match.start(), "end": match.end()}
    match = _LOW.search(base)
    if match:
        return "low", {"quote": match.group(0), "start": match.start(), "end": match.end()}
    return "normal", None


def card(item: dict) -> dict:
    """Who / wants / callback. A field with no transcript span is blank.

    Medical rows keep the verbatim slice only, plus "Check transcript".
    No dates or diagnoses are inferred. No network and no model.
    """
    transcript = item.get("transcript") or item.get("snippet") or ""
    caller = item.get("caller") or item.get("caller_pretty") or item.get("caller_digits") or ""
    base = strip_format(transcript)
    medical = is_medical(base)
    name = extract_name(caller_text(base))
    who_span = _span(base, name) if name else None
    wants_span = _reason_span(base)
    callback_span = _callback_span(base, caller)
    urgency, urgency_span = _urgency_span(base)
    heard = wants_span or who_span
    blank = {
        "who": "",
        "who_provenance": "",
        "who_quote": None,
        "wants": "",
        "wants_provenance": "",
        "wants_quote": None,
        "callback": "",
        "callback_display": "",
        "callback_provenance": "",
        "callback_quote": None,
        "heard_quote": "",
        "heard_span": None,
        "urgency": "normal",
        "urgency_quote": None,
        "medical": medical,
        "note": MEDICAL_NOTE if medical else "",
    }
    if who_span:
        blank["who"] = who_span["quote"]
        blank["who_provenance"] = "said in message"
        blank["who_quote"] = {k: who_span[k] for k in ("quote", "start", "end")}
    if wants_span:
        blank["wants"] = wants_span["quote"]
        blank["wants_provenance"] = "said in message"
        blank["wants_quote"] = wants_span
    if callback_span:
        blank["callback"] = callback_span["digits"]
        blank["callback_display"] = pretty_number(callback_span["digits"])
        blank["callback_provenance"] = "said in message"
        blank["callback_quote"] = {k: callback_span[k] for k in ("quote", "start", "end")}
    if heard:
        blank["heard_quote"] = heard["quote"]
        blank["heard_span"] = {k: heard[k] for k in ("quote", "start", "end")}
    if urgency_span:
        blank["urgency"] = urgency
        blank["urgency_quote"] = urgency_span
    return blank


def build_draft(facts: dict) -> dict:
    """Copy/approve text from card facts. Nothing here is sent."""
    who = str(facts.get("who") or "")
    wants = str(facts.get("wants") or "")
    heard = str(facts.get("heard_quote") or "")
    if facts.get("medical"):
        quote = heard or wants or who
        text = f"\"{quote}\" {MEDICAL_NOTE}." if quote else f"{MEDICAL_NOTE}."
        brief = f"{MEDICAL_NOTE}. Do not add medical details."
    else:
        parts = ["I got your message."]
        if who:
            parts.insert(0, f"Hi {who}.")
        if wants:
            parts.append(f'You said: "{wants}"')
        text = " ".join(parts)
        brief_parts = []
        shown = str(facts.get("callback_display") or "")
        if shown:
            brief_parts.append(f"Call {shown}.")
        if wants:
            brief_parts.append(f'About: "{wants}"')
        brief_parts.append("Confirm only what was said. Nothing is sent from CallCatch.")
        brief = " ".join(brief_parts)
    return {
        "text": _URL.sub("(link)", text),
        "brief": _URL.sub("(link)", brief),
        "queued_only": True,
    }
