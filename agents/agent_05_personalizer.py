"""Agent 05: Personalizer.

For each sendable contact without a sequence, Claude writes the 6-touch sequence
(4 emails + LinkedIn connect note + LinkedIn DM). The angle is chosen from the
account's evidenced "burned" signals. Every draft goes through guardrails.lint_sequence;
on failure Claude gets the issues and retries once. Still failing => state `lint_failed`
(never shown for approval, never sent).
"""
import json
import logging

from anthropic import Anthropic

from agents.common import text_of, tracked
from config import get_config
from db import Account, Contact, Sequence, get_session, is_sendable, kv_delete, kv_get, kv_set
from guardrails import SEQUENCE_KEYS, lint_sequence
from selfheal import record

logger = logging.getLogger(__name__)

ANGLES = {
    "shade":   "Their reorders may come back a different shade. Lead with Shade Band Approval and the honest shade line.",
    "spec":    "Fit/measurement drift between lots. Lead with Spec Lock (signed US-format spec, tolerances) and the measurement report on every sample.",
    "reorder": "Supply went quiet or stock-outs. Lead with Reorder Fast Lane, the Program File, and one named contact who replies within one business day.",
    "hiring":  "They are hiring for sourcing/production. Lead with Friday Floor Report and one named contact, so their team is not chasing a factory.",
    "default": "Order one is easy, order ten is the test. Lead with 'the same on order ten as on order one'.",
}

_SIGNAL_TO_ANGLE = {
    "review_shade": "shade", "review_fit": "spec", "review_quality": "spec",
    "stockout": "reorder", "supplier_trouble": "reorder", "hiring_sourcing": "hiring",
}
_PRIORITY = ["review_shade", "review_fit", "review_quality", "supplier_trouble", "stockout", "hiring_sourcing"]

OFFER_BRIEF = """ABM Denim: men's jeans manufacturer. Has been making jeans for over 30 years, for brands in the UAE, Saudi Arabia and Africa, and now in the US.
Offer: The Order Ten Program. Own-label denim in up to 5 washes, built to a signed spec, the same on order ten as on order one.
Minimum: 2,000 pieces in total, split across up to 5 washes.
Proof points you may use (pick 1-2 per email, never all): a live video walk of the floor before anything is paid; Spec Lock (US-format spec sheet in inches with tolerances that we sign and bulk is measured against); Sample Sprint (photo set and measurement report every sample round); Shade Band Approval (you see the real light-to-dark range of each wash before bulk); Friday Floor Report with one named contact who replies within one business day; Three-Point QC with an AQL report before the balance is paid, own inspector welcome; shade-sorted cartons; Program File + Reorder Fast Lane (reorders skip sampling).
Shade line you may use almost word for word: "We don't promise an identical shade between dye lots. Nobody honest can. What we do: show you the real range of each wash before bulk, let you approve it, and sort every carton by shade lot."
Call to action (pick one per email): "Reply with your volume per run, your deadline and who makes your jeans now." OR "Want a live video walk of our floor before anything else?" """

HARD_RULES = """HARD RULES (a linter rejects the draft if broken):
- Never mention price, cost savings, discounts, samples being free, duty, tariffs, or the word "guarantee".
- Never promise an exact/identical/matching shade. The only shade statement allowed is the negated line above.
- Never use urgency or scarcity (no deadlines, no "limited", no "founding brands", no "programs per quarter").
- No family-business angle. No client brand names. No placeholders or brackets.
- The only quantity you may state is 2,000 pieces. The only years figure is "over 30 years".
- Plain text. No emojis, no bullet lists, no em dashes. Sound like one person writing to one person.
- Emails: max 110 words. subject_1: max 60 chars, lowercase-casual, no clickbait. LinkedIn connect: max 250 chars, NO pitch. LinkedIn DM: max 80 words."""

PERSONA_HINTS = {
    "founder": "Founder/owner: cares about never being embarrassed in front of customers by a bad batch.",
    "sourcing": "Sourcing/production lead: wants zero surprises and a factory they can defend to their boss.",
    "buyer": "Buyer/merchandiser: wants proven fits, reliable washes and steady reorders.",
}


def choose_angle(signals: list[dict]) -> str:
    types = {s.get("type") for s in (signals or [])}
    for t in _PRIORITY:
        if t in types:
            return _SIGNAL_TO_ANGLE[t]
    return "default"


def build_prompt(acc: Account, c: Contact, angle: str, issues: list[str] | None = None) -> str:
    cfg = get_config()
    first = (c.name or "").split()[0] if c.name else "there"
    evidence = "; ".join(f"{s.get('type')}: {s.get('evidence')}" for s in (acc.burned_signals or [])[:3]) or "none"
    p = f"""Write a 6-touch outbound sequence from {cfg.sender_name or 'the ABM Denim sales lead'} ({cfg.sender_role}) to {first}, {c.title or 'a decision maker'} at {acc.name or acc.domain} ({acc.domain}).

{OFFER_BRIEF}

Recipient persona: {PERSONA_HINTS.get(c.persona, '')}
Angle: {ANGLES[angle]}
What we know about them (use at most one specific, true detail; never invent facts): {(acc.site_summary or '')[:600]}
Evidenced pain signals: {evidence}

Touches: email D1 (hook tied to the angle + CTA), email D4 (shade line or proof + credential), email D9 (offer the live floor video walk), email D16 (short breakup; ask who handles sourcing if not them), LinkedIn connect note (D2, no pitch), LinkedIn DM (D8, what a Program File is and why a reorder needs one).
Emails after D1 read as replies in the same thread (no subject). Sign emails "{cfg.sender_name}" only, no title block.

{HARD_RULES}

Return ONLY JSON with exactly these keys: {json.dumps(SEQUENCE_KEYS)}"""
    if issues:
        p += "\n\nYour previous draft broke these rules, fix every one:\n- " + "\n- ".join(issues)
    return p


def parse_sequence(text: str) -> dict | None:
    try:
        data = json.loads(text[text.index("{"): text.rindex("}") + 1])
    except (ValueError, json.JSONDecodeError):
        return None
    if not all(k in data for k in SEQUENCE_KEYS):
        return None
    return {k: str(data[k]).strip() for k in SEQUENCE_KEYS}


def _call_claude(prompt: str) -> dict | None:
    cfg = get_config()
    msg = Anthropic(api_key=cfg.anthropic_api_key).messages.create(
        model=cfg.writer_model, max_tokens=8000, output_config={"effort": "medium"}, messages=[{"role": "user", "content": prompt}])
    return parse_sequence(text_of(msg))


def draft_sequence(acc: Account, c: Contact, writer=_call_claude) -> tuple[dict | None, list[str], str]:
    """Returns (steps, remaining_issues, angle). steps is None if unparseable."""
    angle = choose_angle(acc.burned_signals)
    steps, issues = None, ["unparseable"]
    for attempt in range(2):
        steps = writer(build_prompt(acc, c, angle, issues if attempt else None))
        if steps is None:
            issues = ["unparseable: return valid JSON with exactly the required keys"]
            continue
        issues = lint_sequence(steps)
        if not issues:
            break
    return steps, issues, angle


DRAFT_MAX_ATTEMPTS = 3      # runs in which Claude returned nothing usable, before parking it


@tracked("05_personalizer")
def run(limit: int = 20) -> dict:
    stats = {"drafted": 0, "lint_failed": 0, "skipped": 0, "parked": 0}
    if not get_config().sender_name:
        raise RuntimeError("SENDER_NAME is not set: refusing to draft emails with no sender")

    with get_session() as s:
        have = {sid for (sid,) in s.query(Sequence.contact_id)}
        rows = (s.query(Contact, Account).join(Account, Account.id == Contact.account_id)
                .filter(Account.status == "enriched").order_by(Account.score.desc()).all())
        todo = [(c.id, a.id) for c, a in rows if c.id not in have and is_sendable(c)][:limit]

    for cid, aid in todo:
        with get_session() as s:
            c, a = s.get(Contact, cid), s.get(Account, aid)
            # An API error (outage, bad key) raises: the run fails and the circuit breaker
            # handles it. Only "Claude answered but nothing usable" counts against the contact.
            steps, issues, angle = draft_sequence(a, c)
            key = f"p5_fail:{cid}"
            if steps is None:
                n = int(kv_get(s, key, "0") or 0) + 1
                if n < DRAFT_MAX_ATTEMPTS:
                    kv_set(s, key, str(n))
                    stats["skipped"] += 1
                    continue
                # Park it where a human can write it (Approvals > Write by hand), stop retrying.
                kv_delete(s, key)
                s.add(Sequence(contact_id=cid, angle=angle, steps={k: "" for k in SEQUENCE_KEYS},
                               lint_issues=[f"no usable draft after {n} tries: write it by hand"],
                               state="lint_failed"))
                stats["parked"] += 1
                record("draft_parked", c.email or str(cid), detail="; ".join(issues)[:300])
                continue
            kv_delete(s, key)
            s.add(Sequence(contact_id=cid, angle=angle, steps=steps, lint_issues=issues,
                           state="lint_failed" if issues else "pending"))
            stats["lint_failed" if issues else "drafted"] += 1
    return stats
