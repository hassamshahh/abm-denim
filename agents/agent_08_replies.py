"""Agent 08: Reply Handler + Cal.com bookings.

Webhooks (server.py) call ingest_instantly()/ingest_calcom(): store fast, act on the
deterministic cases immediately (bounce, unsubscribe -> suppression; booking -> alert).
process() runs every few minutes: classify each new reply (regex fast-path, then Claude),
suppress opt-outs, draft a reply for the rest, lint it, post it to the "Replies" sheet tab,
and alert the founder.

Reply drafts are NEVER auto-sent. A human reads the sheet/alert and sends from Instantly.
"""
import json
import logging
import re
from datetime import datetime

from anthropic import Anthropic

from agents.common import alert, text_of, tracked
from config import get_config
from db import (Account, Booking, Contact, Reply, Suppression, get_session)
from guardrails import lint_text
from integrations.sheets import SheetsClient
from selfheal import record

logger = logging.getLogger(__name__)

CATEGORIES = ["interested", "quote_request", "question", "objection", "referral", "not_now",
              "not_interested", "unsubscribe", "ooo", "other"]
NEEDS_DRAFT = {"interested", "quote_request", "question", "objection", "referral", "not_now"}
HOT = {"interested", "quote_request", "referral"}
SUPPRESS = {"unsubscribe", "not_interested"}
LINK_CATEGORIES = {"interested", "quote_request", "question", "objection"}

_UNSUB = re.compile(r"\b(unsubscribe|remove me|take me off|stop (emailing|contacting|sending)|"
                    r"do not (contact|email)|don'?t (contact|email) me)\b", re.I)
_OOO = re.compile(r"\b(out of (the )?office|automatic reply|auto[- ]?reply|on (annual )?leave|"
                  r"on vacation|away from (my )?(desk|email))\b", re.I)

REPLY_TAB = "Replies"
REPLY_HEADERS = ["Reply ID", "Received", "Company", "Contact", "Title", "Email", "Category",
                 "Summary", "Their Reply", "Suggested Reply (edit, then send from Instantly)",
                 "Draft Note", "HANDLED", "Status"]


# ---------- ingestion (called by the webhook endpoints) ----------

def find_contact(s, email: str) -> Contact | None:
    email = email.lower()
    c = s.query(Contact).filter(Contact.email == email).first()
    if c:
        return c
    domain = email.split("@")[-1]
    acc = s.query(Account).filter_by(domain=domain).first()
    return acc.contacts[0] if acc and acc.contacts else None


def suppress(s, value: str, reason: str) -> None:
    value = value.lower()
    if not s.query(Suppression).filter_by(value=value).first():
        s.add(Suppression(value=value, reason=reason))


def ingest_instantly(ev: dict) -> str:
    """Returns: duplicate | bounce | unsubscribe | stored."""
    with get_session() as s:
        if s.query(Reply).filter_by(event_id=ev["event_id"]).first():
            return "duplicate"
        c = find_contact(s, ev["email"])
        r = Reply(event_id=ev["event_id"], contact_id=c.id if c else None, email=ev["email"],
                  kind=ev["kind"], text=ev["text"])
        if ev["kind"] == "bounce":
            suppress(s, ev["email"], "bounce")
            exact = s.query(Contact).filter(Contact.email == ev["email"]).first()
            if exact:
                exact.verify_status = "invalid"          # gate closes immediately
            r.category, r.state = "bounce", "processed"
        elif ev["kind"] == "unsubscribe":
            suppress(s, ev["email"], "unsubscribe")
            r.category, r.state = "unsubscribe", "processed"
        s.add(r)
        return ev["kind"] if ev["kind"] != "reply" else "stored"


def ingest_calcom(ev: dict) -> str:
    """Store/update a booking (idempotent on uid) and alert on new ones."""
    with get_session() as s:
        b = s.query(Booking).filter_by(uid=ev["uid"]).first()
        c = find_contact(s, ev["email"])
        is_new = b is None
        if is_new:
            b = Booking(uid=ev["uid"])
            s.add(b)
        b.contact_id = c.id if c else b.contact_id
        b.attendee_email, b.attendee_name = ev["email"], ev["name"]
        b.start_time, b.status = ev["start"], ev["status"]
        company = ""
        if c:
            company = s.get(Account, c.account_id).name or ""
        note = f"{ev['name'] or ev['email']} ({company or 'unmatched: not in outreach DB'})"
    if ev["status"] == "booked" and is_new:
        alert(f"CALL BOOKED: {note} on {ev['start'] or 'time TBC'}")
    elif ev["status"] == "cancelled":
        alert(f"Call cancelled: {note}")
    return "created" if is_new else "updated"


# ---------- classification + drafting ----------

CLASSIFY_PROMPT = f"""Classify this reply to a cold email from a men's-jeans manufacturer (ABM Denim, MOQ 2,000 pcs).
Return ONLY JSON: {{"category": one of {CATEGORIES}, "summary": "one sentence", "confidence": 0-1}}
Definitions: interested (wants to talk/learn more), quote_request (asks price/MOQ/catalog/samples),
question (asks something specific), objection (pushback: MOQ too high, happy with supplier, etc.),
referral (points us to another person), not_now (maybe later), not_interested (clear no),
unsubscribe (asks to stop), ooo (auto-reply), other.

REPLY:
"""


def classify_text(text: str, client_call=None) -> dict | None:
    if _UNSUB.search(text):
        return {"category": "unsubscribe", "summary": "Asked to stop emailing.", "confidence": 1.0}
    if _OOO.search(text) and len(text) < 600:
        return {"category": "ooo", "summary": "Auto-reply / out of office.", "confidence": 0.9}
    cfg = get_config()
    call = client_call or (lambda prompt: text_of(Anthropic(api_key=cfg.anthropic_api_key).messages.create(
        model=cfg.claude_model, max_tokens=2000, output_config={"effort": "low"},
        messages=[{"role": "user", "content": prompt}])))
    raw = call(CLASSIFY_PROMPT + text[:4000])
    try:
        data = json.loads(raw[raw.index("{"): raw.rindex("}") + 1])
    except (ValueError, json.JSONDecodeError):
        return None
    if data.get("category") not in CATEGORIES:
        return None
    return {"category": data["category"], "summary": str(data.get("summary", ""))[:300],
            "confidence": float(data.get("confidence", 0.5) or 0.5)}


REPLY_RULES = """Write the reply as one person, plain text, max 90 words, no emojis, no bullet lists.
Rules: never state a price, cost, discount or sample cost (if asked, say pricing and sample terms are agreed
on a short call). Never use the words guarantee/guaranteed. Never promise an identical or exact shade
(you may say we show the real shade range of each wash before bulk and sort cartons by shade lot).
The only quantity you may state is the 2,000-piece minimum, split across up to 5 washes. Credential,
if needed: over 30 years making jeans for brands in the UAE, Saudi Arabia and Africa, and now the US.
No urgency, no family angle, no client names, no brackets. If their volume is clearly under 2,000 pieces,
say politely that ABM is not the right fit for that size. Do not include a booking link (it is added later)."""


def build_reply_prompt(category: str, their_text: str, sender: str) -> str:
    goal = {"interested": "Thank them, ask for volume per run, deadline and current factory, and suggest a short call.",
            "quote_request": "Explain pricing/samples are agreed on a short call, ask volume per run and deadline.",
            "question": "Answer using only the offer facts; then suggest a short call.",
            "objection": "Acknowledge the concern honestly; answer with one concrete proof point (live floor video before any payment, signed spec, AQL report before balance).",
            "referral": "Thank them, ask them to make a short intro or share the right person's name.",
            "not_now": "Acknowledge, ask when it would make sense to check back. No pitch."}[category]
    return (f"You are {sender} at ABM Denim replying to a prospect.\nGoal: {goal}\n{REPLY_RULES}\n\n"
            f"THEIR MESSAGE:\n{their_text[:3000]}\n\nReturn ONLY the reply text, signed \"{sender}\".")


def draft_reply(category: str, their_text: str, writer=None) -> tuple[str, str]:
    """Returns (draft, note). Empty draft + note when it cannot be made compliant."""
    cfg = get_config()
    call = writer or (lambda prompt: text_of(Anthropic(api_key=cfg.anthropic_api_key).messages.create(
        model=cfg.writer_model, max_tokens=4000, output_config={"effort": "medium"},
        messages=[{"role": "user", "content": prompt}])))
    prompt = build_reply_prompt(category, their_text, cfg.sender_name or "ABM Denim sales")
    issues: list[str] = []
    for attempt in range(2):
        text = call(prompt if not attempt else prompt + "\n\nFix these rule violations:\n- " + "\n- ".join(issues)).strip()
        issues = lint_text(text, reply_mode=True)
        if not issues:
            if category in LINK_CATEGORIES and cfg.calcom_booking_link:
                text += f"\n\nYou can pick a time here: {cfg.calcom_booking_link}"
            return text, ""
    return "", "draft_failed: " + " | ".join(issues[:3]) + " (write this one by hand)"


FREE_MAIL = {"gmail.com", "googlemail.com", "yahoo.com", "hotmail.com", "outlook.com", "live.com",
             "msn.com", "icloud.com", "me.com", "aol.com", "proton.me", "protonmail.com", "gmx.com"}


def apply_classification(s, r: Reply, cls: dict, writer=None) -> None:
    r.category, r.summary = cls["category"], cls["summary"]
    if r.category in SUPPRESS:
        suppress(s, r.email, r.category)
        r.draft_note = "suppressed: no further emails"
        if r.category == "not_interested":
            # A clear "no" speaks for the company: block its whole domain (audit 2026-12-22).
            c = s.get(Contact, r.contact_id) if r.contact_id else None
            a = s.get(Account, c.account_id) if c else None
            domain = (a.domain if a else r.email.split("@")[-1]).lower()
            if domain and domain not in FREE_MAIL:
                suppress(s, domain, "not_interested_company")
                r.draft_note = f"suppressed: no further emails to anyone at {domain}"
    elif r.category in NEEDS_DRAFT:
        r.suggested_reply, r.draft_note = draft_reply(r.category, r.text or "", writer)
    r.state = "processed"


@tracked("08_replies")
def process(classify=classify_text, writer=None) -> dict:
    stats = {"processed": 0, "hot": 0, "suppressed": 0, "needs_human": 0, "pushed": 0, "handled": 0}
    with get_session() as s:
        ids = [r.id for r in s.query(Reply).filter_by(state="new", kind="reply").limit(50)]

    for rid in ids:
        with get_session() as s:
            r = s.get(Reply, rid)
            r.attempts += 1
            try:
                cls = classify(r.text or "")
            except Exception as e:
                logger.warning("Classification failed for reply %s: %s", rid, e)
                cls = None
            if cls is None:
                if r.attempts >= 3:
                    r.state, r.category = "needs_human", "other"
                    r.draft_note = "could not classify automatically: read it yourself"
                    stats["needs_human"] += 1
                    record("reply_unclassified", f"reply {r.id}", detail=f"From {r.email}: {(r.text or '')[:300]}")
                continue
            apply_classification(s, r, cls, writer)
            stats["processed"] += 1
            stats["suppressed"] += r.category in SUPPRESS
            if r.category in HOT:
                stats["hot"] += 1
                alert(f"HOT REPLY ({r.category}) from {r.email}: {r.summary}")

    if get_config().sheet_id:
        stats.update(_sheet_sync())
    return stats


def _sheet_sync() -> dict:
    out = {"pushed": 0, "handled": 0}
    sheets = SheetsClient()
    ws = sheets.tab(REPLY_TAB, REPLY_HEADERS)
    rows = []
    with get_session() as s:
        due = s.query(Reply).filter(Reply.sheet_pushed.is_(False),
                                    Reply.state.in_(["processed", "needs_human"]),
                                    Reply.kind == "reply").all()
        for r in due:
            c = s.get(Contact, r.contact_id) if r.contact_id else None
            a = s.get(Account, c.account_id) if c else None
            rows.append([r.id, r.received_at.strftime("%Y-%m-%d %H:%M"), (a.name or a.domain) if a else "",
                         c.name if c else "", c.title if c else "", r.email, r.category or "",
                         r.summary or "", r.text or "", r.suggested_reply or "", r.draft_note or "",
                         "", "new"])
            r.sheet_pushed = True
        if rows:
            ws.append_rows(rows, value_input_option="RAW")
            sheets.dropdown(ws, REPLY_HEADERS.index("HANDLED"), ["Handled"])
            out["pushed"] = len(rows)
    for i, rec in enumerate(ws.get_all_records()):
        if str(rec.get("HANDLED", "")).strip().lower() != "handled" or str(rec.get("Status", "")) == "handled":
            continue
        with get_session() as s:
            r = s.get(Reply, int(rec["Reply ID"]))
            if r:
                r.state = "handled"
                out["handled"] += 1
        ws.update_cell(i + 2, REPLY_HEADERS.index("Status") + 1, "handled")
    return out
