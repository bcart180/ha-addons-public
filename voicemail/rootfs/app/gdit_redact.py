"""Redaction helpers (0.8.11).  0.9.7: the GDIT notice no longer carries a synopsis.

The GDIT notice now has the caller label, the callback number, the time, whether a
voicemail was left, and one fixed line (CoS decision D-A, 2026-12-14); nothing the
caller said is read.  The label check below still guards the name.  safe_purpose and
the word lists stay as a hardened, tested filter for any other short caller-supplied
text.  When nothing safe is left the line is FALLBACK_PURPOSE.

Deny-list by design: a clause that mentions family, health or VA matters, the
home address, money or accounts, or classified or government work is dropped
whole.  Any run of four or more digits, any email address, and any link also
make a clause unsafe.
"""
from __future__ import annotations

import re
import unicodedata

FALLBACK_PURPOSE = "Personal call; details withheld."
PURPOSE_MAX = 160  # 0.9.5: whole synopsis incl. the closing period
LABEL_MAX = 40

_FAMILY = (
    r"wife|husband|spouse|partner|son|sons|daughter|daughters|kid|kids|"
    r"child|children|mom|mother|mommy|dad|father|daddy|brother|sister|grandma|grandpa|grandmother|grandfather|"
    r"aunt|uncle|cousin|niece|nephew|family|baby|parent|parents|girlfriend|boyfriend|fiance|fiancee|ex|"
    r"custody|school|teacher|daycare"
)
_HEALTH = (
    r"doctor|doctors|dr|physician|nurse|appointment|appointments|appt|medical|medicine|medication|medications|"
    r"prescription|prescriptions|pharmacy|clinic|hospital|health|healthcare|therapy|therapist|psychiatrist|"
    r"psychiatry|psychologist|psychology|counselor|counseling|dentist|dental|surgery|surgeon|diagnosis|diagnosed|"
    r"symptom|symptoms|treatment|lab|labs|mychart|pain|injury|injured|sick|illness|cancer|mental|anxiety|"
    r"depression|depressed|ptsd|urgent|checkup|exam|physical|cardiologist|dermatologist|"
    r"orthopedic|specialist|referral|va|veteran|veterans|claim|claims|disability|rating|compensation|tricare|"
    r"benefits|c&p|pt|mri|xray|x-ray|scan|blood|vaccine|covid"
)
_ADDRESS = (
    r"address|zip|house|home|apartment|apt|suite|unit|neighborhood|gate|code|"
    r"st|street|ave|avenue|rd|road|drive|ln|lane|way|blvd|boulevard|ct|court|pl|place|cir|circle|ter|terrace"
)
_MONEY = (
    r"dollar|dollars|money|bank|banks|account|accounts|routing|card|credit|debit|loan|loans|mortgage|payment|"
    r"payments|pay|paid|balance|bill|bills|invoice|tax|taxes|irs|insurance|refund|"
    r"deposit|transfer|wire|venmo|zelle|paypal|bitcoin|crypto|stock|stocks|invest|investment|salary|ssn|"
    r"social|security|budget|debt|collections|collection|lien|lawsuit|lawyer|attorney|legal"
)
_GOV = (
    r"scif|classified|unclassified|secret|clearance|ts|sci|dod|government|govt|federal|agency|gdit|contract|"
    r"contracts|contractor|program|mission|nsa|cia|dia|fbi|intelligence|navy|army|marines|marine|air|force|"
    r"military|deployment|deployed|badge|facility|sipr|niprnet|nipr|jwics|opsec|polygraph|investigation"
)
# Personal names, the home street and city, and bank names are deliberately NOT in this public
# file.  They come from the private add-on option `gdit_redact_words` (see set_private_words).
# "school", "home", "house", "way", "code", "air", "force", "program", "unit", "gate",
# "place", "court", "drive" are deliberately broad: a clause that uses them is dropped, not edited.

_WORDS = re.compile(r"\b(?:%s)\b" % "|".join((_FAMILY, _HEALTH, _ADDRESS, _MONEY, _GOV)), re.I)
_DIGIT_RUN = re.compile(r"\d[\d\s().\-]{2,}\d|\d{4,}")
_EMAIL = re.compile(r"[^\s@]+@[^\s@]+")
_LINK = re.compile(r"https?:|www\.|\.com\b|\.net\b|\.org\b|\.gov\b|\.mil\b|://", re.I)
_MONEY_SIGN = re.compile(r"[$€£%#@]")
_STREET = re.compile(r"\b\d{1,6}\s+[A-Za-z0-9]+(?:\s+[A-Za-z0-9]+){0,3}\s+"
                     r"(?:st|street|ave|avenue|rd|road|dr|drive|ln|lane|way|blvd|ct|court|pl|place|cir|circle|ter|terrace)\b", re.I)
# 0.9.6 (SA M-1): the deny-list above is exact words only, so the synopsis is also
# refused on stems and plurals, spelled-out digit runs, and any non-ASCII letter.
_INVISIBLE = re.compile(r"[\u00ad\u200b-\u200f\u2028-\u202e\u2060-\u206f\ufeff]")
_NON_ASCII = re.compile(r"[^\x00-\x7f\u2018\u2019\u201c\u201d\u2013\u2014\u2026]")
_NUMWORD = r"(?:zero|oh|one|two|three|four|five|six|seven|eight|nine|ten)"
_NUMWORD_RUN = re.compile(r"\b%s(?:[\s,.\-]+%s){3,}\b" % (_NUMWORD, _NUMWORD), re.I)
_STEMS = re.compile(
    r"\b(?:psych\w*|therap\w*|medic\w*|pharm\w*|prescri\w*|diagnos\w*|ortho\w*|counsel\w*|rehab\w*|detox\w*|"
    r"sober\w*|alcohol\w*|addict\w*|suicid\w*|overdos\w*|ketamin\w*|spravato|psilocyb\w*|tms|rx|meds?|refills?|"
    r"v\.?\s?a\.?|ptsd|er|hospice|oncolog\w*|chemo\w*|pregnan\w*|divorc\w*|separat\w*|custod\w*|visitation|"
    r"guardian|grandkid\w*|step\w+|in-laws?|bucks|grand|thousand|hundred|million|cash|owe\w*|rent|landlord|"
    r"lease|evict\w*|fees?|fines?|pension|retire\w*|tsp|ira|cac|deers|rapids|"
    r"doctor\w*|nurs\w*|clinic\w*|hospital\w*|surg\w*|appoint\w*|disab\w*|veteran\w*|anxi\w*|depress\w*|"
    r"trauma\w*|insur\w*|mortgag\w*|bank\w*|loan\w*|salar\w*|child\w*|famil\w*|spous\w*|wife\w*|husband\w*)\b", re.I)
# 0.9.7 (SA L-2): residual classes.  Dotted acronyms (P.T.S.D.), hyphen splits (re-hab), money
# shorthand (5k, 401k), drug names, and legal or personal-event words.  The text is also
# tested squashed (dots between single letters and hyphens inside words removed), and
# fully squashed (every non-alphanumeric removed) against a short list of long tokens.
_DOTTED = re.compile(r"\b(?:[A-Za-z]\.){2,}[A-Za-z]?\b")
_SPLIT = re.compile(r"(?<=[A-Za-z])[-\u2011]+(?=[A-Za-z])")
_KMONEY = re.compile(r"\b\d+(?:\.\d+)?\s?(?:k|m|mm|grand)\b", re.I)
_MORE = re.compile(
    r"\b(?:dui|dwi|arrest\w*|police|jail|prison|funeral|death|died|dying|passed\s+away|affair|cheat\w*|"
    r"abortion|miscarriage|bankrupt\w*|garnish\w*|foreclos\w*|repossess\w*|sertraline|trazodone|zoloft|"
    r"prozac|xanax|adderall|lexapro|wellbutrin|mushrooms?|psychedelic\w*|session|"
    r"oxycodone|hydrocodone|percocet|vicodin|ambien|ativan|valium|klonopin|gabapentin|lisinopril|"
    r"metformin|ibuprofen|tramadol|fentanyl|morphine|cannabis|marijuana|weed|opioid\w*|methadone|"
    r"buprenorphine|suboxone|naltrexone|antidepress\w*|lawsuit\w*|subpoena\w*|court|attorney\w*)\b", re.I)
_SQUASHED_TOKENS = (
    "ptsd", "rehab", "alcohol", "ketamine", "psych", "therap", "medic", "pharm", "prescri", "suicid",
    "overdose", "xanax", "zoloft", "prozac", "adderall", "sertraline", "oxycodone", "percocet", "hydrocodone",
    "arrest", "funeral", "divorce", "bankrupt", "hospital", "doctor", "diagnos", "counsel", "sober", "detox",
)
_SQUASH_ALNUM = re.compile(r"[^a-z0-9]+")
_LABEL_OK = re.compile(r"^[A-Za-z][A-Za-z .'\-]{0,38}[A-Za-z.]$")


_PRIVATE: "re.Pattern | None" = None


def set_private_words(csv: str) -> int:
    """Load the owner's private deny-list (names, street, city, banks) from the add-on option.

    Comma- or newline-separated words and phrases; matched whole-word, case-insensitive.
    Returns how many entries were loaded.  Kept out of the public source on purpose.
    """
    global _PRIVATE
    words = [w.strip() for w in re.split(r"[,\n]", str(csv or "")) if w.strip()]
    _PRIVATE = (re.compile(r"(?<!\w)(?:%s)(?!\w)" % "|".join(re.escape(w) for w in words), re.I)
                if words else None)
    return len(words)


def configured() -> bool:
    """True once the private deny-list is loaded.  Until then names and free text are withheld."""
    return _PRIVATE is not None


def normalize(text: str) -> str:
    """NFKC, then drop zero-width, soft-hyphen and bidi characters (fullwidth and other
    compatibility letters become plain ASCII, so they cannot hide a listed word)."""
    return _INVISIBLE.sub("", unicodedata.normalize("NFKC", str(text or "")))


def extra_unsafe(text: str) -> bool:
    """0.9.6: a non-ASCII letter, a spelled-out digit run, or a stem hit."""
    t = normalize(text)
    return bool(_NON_ASCII.search(t) or _NUMWORD_RUN.search(t) or _STEMS.search(t))


def squash(text: str) -> str:
    """Dotted acronyms and hyphen splits joined up: "P.T.S.D." -> "PTSD", "re-hab" -> "rehab"."""
    t = _DOTTED.sub(lambda m: m.group(0).replace(".", ""), normalize(text))
    return _SPLIT.sub("", t)


def residual_unsafe(text: str) -> bool:
    """0.9.7: the classes the word lists above miss, tested on the text and on squashed copies."""
    t = normalize(text)
    joined = squash(t)
    if _KMONEY.search(t) or _MORE.search(t) or _MORE.search(joined) or _KMONEY.search(joined):
        return True
    if _STEMS.search(joined) or _NUMWORD_RUN.search(joined):
        return True
    flat = _SQUASH_ALNUM.sub("", t.lower())
    return any(tok in flat for tok in _SQUASHED_TOKENS)


def unsafe(text: str) -> bool:
    """True when the text mentions anything the GDIT notice must never carry."""
    t = normalize(text)
    if extra_unsafe(t) or residual_unsafe(t):
        return True
    joined = squash(t)
    if joined != t and (_WORDS.search(joined) or (_PRIVATE is not None and _PRIVATE.search(joined))):
        return True
    if _PRIVATE is not None and _PRIVATE.search(t):
        return True
    if _WORDS.search(t) or _DIGIT_RUN.search(t) or _EMAIL.search(t) or _LINK.search(t):
        return True
    return bool(_MONEY_SIGN.search(t) or _STREET.search(t))


def _clean(text: str) -> str:
    t = re.sub(r"[\x00-\x1f\x7f]+", " ", normalize(text))
    return re.sub(r"\s+", " ", t).strip()


def safe_label(name: str, number_tail: str = "") -> str:
    """The caller's name when it is plain and safe, else the last four digits, else a generic label."""
    n = _clean(name)
    if configured() and n and _LABEL_OK.fullmatch(n) and not unsafe(n) and n.casefold() not in ("unknown", "unknown caller", "caller"):
        return n[:LABEL_MAX]
    tail = re.sub(r"\D", "", str(number_tail or ""))[-4:]
    if len(tail) == 4:
        return f"number ending {tail}"
    return "unknown caller"


_GREETING = re.compile(r"^(hi|hello|hey|good (morning|afternoon|evening)|this is|it'?s|my name is)\b", re.I)


def safe_purpose(*sources: str) -> str:
    """One short neutral sentence, or FALLBACK_PURPOSE when anything is doubtful.

    0.9.6 (SA M-1): no fragment salvage.  If ANY sentence of ANY source is unsafe
    (deny-list word, stem, spelled-out number run, non-ASCII letter, digits, link),
    the whole line is the fixed fallback, because the sources describe the same call.
    """
    if not configured():
        return FALLBACK_PURPOSE  # fail closed: no private deny-list, no free text
    cands = []
    for source in sources:
        text = _clean(source)
        if not text:
            continue
        for sentence in re.split(r"(?<=[.!?])\s+|\n", text):
            sentence = sentence.strip(" .!?;,")
            if not sentence:
                continue
            if unsafe(sentence):
                return FALLBACK_PURPOSE
            cands.append(sentence)
    for cand in cands:
        if _GREETING.match(cand) and len(cand.split()) <= 6:
            continue
        return _finish(cand)
    return FALLBACK_PURPOSE  # nothing, or only a greeting: not a purpose


def _finish(text: str) -> str:
    t = _clean(text)
    room = PURPOSE_MAX - 1  # leave room for the closing period
    if len(t) > room:
        cut = t[:room]
        space = cut.rfind(" ")
        t = cut[:space] if space >= room // 2 else cut  # cut at a word, not mid-word
    t = t.rstrip(" ,;:-")
    if not t:
        return FALLBACK_PURPOSE
    t = t[0].upper() + t[1:]
    return t if t[-1] in ".!?" else t + "."


def purpose_is_safe(text: str) -> bool:
    """Sender-side check of a finished purpose line."""
    t = _clean(text)
    if t == FALLBACK_PURPOSE:
        return True
    return configured() and bool(t) and len(t) <= PURPOSE_MAX and t[-1] in ".!?" and not unsafe(t[:-1])


_FAMILY_WORDS = re.compile(r"\b(?:%s)\b" % _FAMILY, re.I)


def is_family_caller(name: str) -> bool:
    """True when the caller's name is a family relationship word or on the private deny-list.

    The private list also holds the home street, city and bank names, which a caller
    name will not be, so a private-list hit on the name is treated as family.
    False while the private list is not loaded: the caller then reads "unknown caller".
    """
    n = _clean(name)
    if not configured() or not n:
        return False
    return bool(_PRIVATE.search(n) or _FAMILY_WORDS.search(n))


def label_is_safe(text: str) -> bool:
    t = _clean(text)
    if t in ("unknown caller", "Family member"):
        return True
    m = re.fullmatch(r"number ending \d{4}", t)
    if m:
        return True
    return configured() and bool(_LABEL_OK.fullmatch(t)) and not unsafe(t)
