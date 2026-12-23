"""Messaging guardrails: the hard rules from ABM Denim.pdf, enforced in code.

lint_text() / lint_sequence() return a list of issue strings; empty list = clean.
Applied to (1) every Claude draft before it reaches the approval sheet and
(2) every human edit before an approval is accepted.

Rules (PDF section 11 + "Rules this offer keeps"):
  no price / sample cost / duty / tariff talk      no "guarantee"
  no exact-colour or shade-match promise           no pressure tactics
  no family-business angle                         no bracketed placeholders
  MOQ is 2,000 pcs only                            credential is "over 30 years"
  no founding-brand / quarterly-intake scarcity until the owner signs off
  not offered: money-back, free samples, air freight at our cost, lab dip / Pantone
"""
import re

from config import get_config

SEQUENCE_KEYS = ["subject_1", "body_1", "body_2", "body_3", "body_4", "li_connect", "li_dm"]

MAX_EMAIL_WORDS = 130
MAX_SUBJECT_CHARS = 70
MAX_LI_CONNECT_CHARS = 280
MAX_LI_DM_WORDS = 90

_DAYS = r"(monday|tuesday|wednesday|thursday|friday|saturday|sunday|tomorrow|tonight)"
_RULES = [
    ("price_figure", r"\$\s?\d|\b(cheap|cheaper|cheapest|discount\w*|lowest cost|"
                     r"low[- ]cost|per[- ]piece|per pc|per unit|save \d+\s?%)\b|"
                     # figures in words / savings claims (audit 2026-12-22)
                     r"\b\d[\d,\.]*\s*(dollars?|bucks|usd|cents|euros?)\b|\busd\s?\d|"
                     r"\b\d+\s?(%|percent)\s+(less|lower|below|cheaper|under|off|savings?|saving)\b|"
                     r"\b(half|a fraction of) (the|what) (price|cost)|\b(costs?|priced) (about |around |roughly |just |only )?\d"),
    ("tariff_duty", r"\b(tariffs?|duty|duties|customs duty|import tax|trade war)\b"),
    ("guarantee", r"\bguarantee[sd]?\b|\bguaranty\b"),
    ("pressure", r"\b(act now|limited time|last chance|hurry|don'?t miss|urgent(ly)?|expires?|"
                 r"prices? (are )?(going|will go) up|only \d+ (spots?|slots?|places?))\b|"
                 r"\b(reply|respond|answer|book|decide|confirm|sign|let me know)( back)? (by|before) "
                 + _DAYS + r"\b|\bby (the )?end of (the |this )?(day|week|month)\b|\b(eod|eow)\b"),
    ("family_angle", r"\bfamily\b"),
    ("placeholder", r"[\[\]{}]|<[^>]+>|\bTODO\b|\bXXX\b"),
    ("not_offered", r"money[- ]back|air freight|unlimited remakes|lab[- ]dips?|pantone|"
                    r"\b(free|complimentary|no[- ]cost|no[- ]charge)\s+(\w+\s+)?samples?\b|"
                    r"\bsamples?\b[^.!?\n]{0,30}\b(free|on us|on the house|at no (cost|charge)|"
                    r"complimentary|free of charge)\b"),
]
# Cold emails never mention price at all. Replies may say "pricing is agreed on the call"
# (a buyer asked), but still never state a figure, discount or per-piece cost.
_PRICE_WORD = ("price_word", r"\b(price|prices|pricing|priced|savings?)\b")
_SCARCITY = ("scarcity", r"\b(founding (us )?brands?|programs? (a|per|each) quarter|intake (closes|closing|closed)|"
                         r"(spots?|places?|slots?|openings?) left)\b|"
                         r"\bonly (take|taking|accept|accepting|work with|working with|have room for|onboard|"
                         r"onboarding|open)\b[^.!?\n]{0,25}\b(brands?|clients?|customers?|partners?|programs?)\b|"
                         r"\b(few|limited|two|three|four|five|\d+) (spots?|slots?|openings?|places?)\b")

_COLOUR_CLAIM = re.compile(
    r"\b(exact|perfect|identical|same|matching|precise)\s+(colou?rs?|shades?)\b|"
    r"\bcolou?r[- ]match(ed|es|ing)?\b|\bshade[- ]match(ed|es|ing)?\b|\bmatch(es)? (the |your )?(colou?r|shade)\b",
    re.I)
_NEGATION = re.compile(r"\b(don'?t|do not|can'?t|cannot|won'?t|never|nobody|no honest|not promise|"
                       r"no one|isn'?t|aren'?t)\b", re.I)
_PIECES = re.compile(r"(\d[\d,\.]*)\s*(k)?[\s-]*(pieces?|pcs|units?|pairs?|jeans|garments?)\b", re.I)
_YEARS = re.compile(r"\b(\d{1,3})\s*\+?\s*years?\b", re.I)
# Other ways of stating the credential: a founding year, decades, or a years figure in words.
_CREDENTIAL_OTHER = re.compile(
    r"\b(since|founded in|established( in)?|est\.?|started in|in business since) (19|20)\d{2}\b|"
    r"\b(\d+|two|three|four|five|several|many) decades?\b|"
    r"\b(ten|fifteen|twenty|twenty[- ]five|thirty[- ]five|forty|fifty|sixty)\s+years?\b", re.I)
# A shade claim is allowed only when a negation comes BEFORE it in the same clause
# ("We don't promise an identical shade"), not anywhere in the sentence.
_CLAUSE_BREAK = re.compile(r"[,;:]|\b(and|but|while|though|although|so|yet|however)\b", re.I)


def _sentences(text: str) -> list[str]:
    return [s for s in re.split(r"(?<=[.!?])\s+|\n+", text) if s.strip()]


def lint_text(text: str, scarcity_enabled: bool | None = None, reply_mode: bool = False) -> list[str]:
    if scarcity_enabled is None:
        scarcity_enabled = get_config().scarcity_enabled
    issues: list[str] = []
    rules = list(_RULES) + ([] if scarcity_enabled else [_SCARCITY]) + ([] if reply_mode else [_PRICE_WORD])
    for code, pattern in rules:
        m = re.search(pattern, text, re.I)
        if m:
            issues.append(f"{code}: '{m.group(0)}'")

    # Colour/shade promises are only allowed inside a negated sentence (the anti-guarantee).
    for sent in _sentences(text):
        flagged = False
        for m in _COLOUR_CLAIM.finditer(sent):
            before = sent[:m.start()]
            breaks = list(_CLAUSE_BREAK.finditer(before))
            clause = before[breaks[-1].end():] if breaks else before
            if not _NEGATION.search(clause):
                issues.append(f"shade_promise: '{m.group(0)}'")
                flagged = True
                break
        if flagged:
            break

    for m in _PIECES.finditer(text):
        raw = m.group(1).replace(",", "")
        try:
            n = float(raw) * (1000 if m.group(2) else 1)
        except ValueError:
            continue
        if int(n) != 2000:
            issues.append(f"moq: '{m.group(0)}' (only 2,000 pieces may be stated)")

    for m in _YEARS.finditer(text):
        if m.group(1) != "30":
            issues.append(f"credential: '{m.group(0)}' (must be 'over 30 years')")
    m = _CREDENTIAL_OTHER.search(text)
    if m:
        issues.append(f"credential: '{m.group(0)}' (must be 'over 30 years')")
    return issues


def lint_sequence(steps: dict, scarcity_enabled: bool | None = None) -> list[str]:
    issues: list[str] = []
    for key in SEQUENCE_KEYS:
        if not str(steps.get(key, "")).strip():
            issues.append(f"{key}: missing")
    for key in SEQUENCE_KEYS:
        text = str(steps.get(key, ""))
        if not text.strip():
            continue
        for i in lint_text(text, scarcity_enabled):
            issues.append(f"{key}: {i}")

    if len(str(steps.get("subject_1", ""))) > MAX_SUBJECT_CHARS:
        issues.append(f"subject_1: longer than {MAX_SUBJECT_CHARS} chars")
    for key in ("body_1", "body_2", "body_3", "body_4"):
        if len(str(steps.get(key, "")).split()) > MAX_EMAIL_WORDS:
            issues.append(f"{key}: longer than {MAX_EMAIL_WORDS} words")
    if len(str(steps.get("li_connect", ""))) > MAX_LI_CONNECT_CHARS:
        issues.append(f"li_connect: longer than {MAX_LI_CONNECT_CHARS} chars")
    if len(str(steps.get("li_dm", "")).split()) > MAX_LI_DM_WORDS:
        issues.append(f"li_dm: longer than {MAX_LI_DM_WORDS} words")
    if "pitch" in str(steps.get("li_connect", "")).lower():
        issues.append("li_connect: must not pitch")
    return issues
