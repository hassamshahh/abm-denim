"""Agent 09: Weekly report + health check.

compute_metrics(): funnel for the window + all-time cohort breakdowns (by angle, persona,
source) of launched sequences -> replies -> positive replies -> bookings.
suggestions(): deterministic tuning advice (no LLM): pause what has produced nothing
after enough volume, double down on what works, stop everything if bounces spike.
health(): last successful run per agent; alerts when an agent has gone stale.
"""
import logging
from collections import Counter
from datetime import datetime, timedelta

from agents.common import alert, tracked
from config import get_config
from db import (Account, AgentRun, Booking, Contact, Reply, Sequence, get_session)
from integrations.sheets import SheetsClient

logger = logging.getLogger(__name__)

POSITIVE = {"interested", "quote_request"}
MIN_COHORT = 20            # launched contacts needed before judging a segment
BOUNCE_ALERT_RATE = 0.02   # pause sending above this

# agent run name -> max hours since last successful run before it is "stale"
EXPECTED_MAX_AGE_H = {
    "01_sourcer": 30, "02_pain": 3, "03_scorer": 3, "04_enricher": 3, "05_personalizer": 3,
    "06_approval": 1, "07_sender": 80, "07_linkedin_queue": 80, "08_replies": 1, "10_healer": 2, "11_backup": 30,
}
# An agent that has never succeeded is only "stale" once this process has been up longer than
# its window: right after a deploy or restart every agent gets its first scheduled slot.
STARTED_AT = datetime.utcnow()


def _rate(n: int, d: int) -> float:
    return round(100.0 * n / d, 1) if d else 0.0


def compute_metrics(since: datetime, until: datetime) -> dict:
    with get_session() as s:
        in_win = lambda col: (col >= since) & (col < until)          # noqa: E731
        m = {
            "window": {"since": since, "until": until},
            "accounts_sourced": s.query(Account).filter(in_win(Account.created_at)).count(),
            "contacts_found": s.query(Contact).filter(in_win(Contact.created_at)).count(),
            "sequences_drafted": s.query(Sequence).filter(in_win(Sequence.created_at)).count(),
            "launched": s.query(Sequence).filter(in_win(Sequence.launched_at)).count(),
            "replies": s.query(Reply).filter(in_win(Reply.received_at), Reply.kind == "reply").count(),
            "bounces": s.query(Reply).filter(in_win(Reply.received_at), Reply.kind == "bounce").count(),
            "unsubscribes": s.query(Reply).filter(in_win(Reply.received_at),
                                                  Reply.category == "unsubscribe").count(),
            "positive": s.query(Reply).filter(in_win(Reply.received_at), Reply.category.in_(POSITIVE)).count(),
            "bookings": s.query(Booking).filter(in_win(Booking.created_at), Booking.status == "booked").count(),
        }
        m["reply_rate"] = _rate(m["replies"], m["launched"])
        m["positive_rate"] = _rate(m["positive"], m["launched"])
        m["booking_rate"] = _rate(m["bookings"], m["launched"])

        # All-time bounce rate (stable signal) + cohort breakdowns
        all_launched = s.query(Sequence).filter(Sequence.launched_at.isnot(None)).count()
        all_bounces = s.query(Reply).filter(Reply.kind == "bounce").count()
        m["bounce_rate_all_time"] = _rate(all_bounces, all_launched)

        replied = {}
        for r in s.query(Reply).filter(Reply.kind == "reply", Reply.contact_id.isnot(None)):
            replied.setdefault(r.contact_id, set()).add(r.category)
        booked = {b.contact_id for b in s.query(Booking).filter_by(status="booked") if b.contact_id}

        cohorts = {"angle": {}, "persona": {}, "source": {}}
        rows = (s.query(Sequence, Contact, Account)
                .join(Contact, Contact.id == Sequence.contact_id)
                .join(Account, Account.id == Contact.account_id)
                .filter(Sequence.launched_at.isnot(None)).all())
        for seq, c, a in rows:
            cats = replied.get(c.id, set())
            for dim, val in (("angle", seq.angle), ("persona", c.persona), ("source", a.source)):
                d = cohorts[dim].setdefault(val or "unknown",
                                            {"launched": 0, "replied": 0, "positive": 0, "booked": 0})
                d["launched"] += 1
                d["replied"] += bool(cats)
                d["positive"] += bool(cats & POSITIVE)
                d["booked"] += c.id in booked
        m["cohorts"] = cohorts
    return m


def suggestions(m: dict) -> list[str]:
    out: list[str] = []
    if m["bounce_rate_all_time"] > BOUNCE_ALERT_RATE * 100:
        out.append(f"STOP: bounce rate {m['bounce_rate_all_time']}% is above {BOUNCE_ALERT_RATE:.0%}. "
                   "Pause launches and re-check verification before sending more.")
    for dim, vals in m["cohorts"].items():
        judged = {k: v for k, v in vals.items() if v["launched"] >= MIN_COHORT}
        for k, v in judged.items():
            if v["positive"] == 0 and v["booked"] == 0:
                out.append(f"Pause {dim} '{k}': {v['launched']} launched, no positive replies or bookings.")
        if judged:
            best = max(judged.items(), key=lambda kv: (kv[1]["positive"] + 2 * kv[1]["booked"]) / kv[1]["launched"])
            b = best[1]
            if b["positive"] + b["booked"] > 0:
                out.append(f"Do more of {dim} '{best[0]}': {_rate(b['positive'], b['launched'])}% positive, "
                           f"{b['booked']} booked from {b['launched']}.")
    if not out:
        out.append(f"Not enough volume yet to judge any segment (need {MIN_COHORT}+ launched per segment).")
    return out


def render_rows(m: dict, tips: list[str]) -> list[list]:
    w = m["window"]
    rows = [[f"WEEK {w['since']:%Y-%m-%d} to {w['until']:%Y-%m-%d}"],
            ["Accounts sourced", m["accounts_sourced"], "Contacts found", m["contacts_found"],
             "Sequences drafted", m["sequences_drafted"]],
            ["Launched", m["launched"], "Replies", m["replies"], f"Reply rate {m['reply_rate']}%"],
            ["Positive replies", m["positive"], f"Positive rate {m['positive_rate']}%",
             "Bookings", m["bookings"], f"Booking rate {m['booking_rate']}%"],
            ["Bounces", m["bounces"], "Unsubscribes", m["unsubscribes"],
             f"Bounce rate (all time) {m['bounce_rate_all_time']}%"]]
    for dim, vals in m["cohorts"].items():
        for k, v in sorted(vals.items(), key=lambda kv: -kv[1]["launched"]):
            rows.append([f"by {dim}", k, "launched", v["launched"], "replied", v["replied"],
                         "positive", v["positive"], "booked", v["booked"]])
    rows += [["TUNING"]] + [[t] for t in tips] + [[""]]
    return rows


@tracked("09_report")
def weekly_report(now: datetime | None = None) -> dict:
    now = now or datetime.utcnow()
    m = compute_metrics(now - timedelta(days=7), now)
    tips = suggestions(m)
    if get_config().sheet_id:
        ws = SheetsClient().tab("Weekly Report", ["Weekly report (newest at bottom)"])
        ws.append_rows(render_rows(m, tips), value_input_option="RAW")
    heal = incident_digest(now - timedelta(days=7), now)
    alert(f"Weekly report: {m['launched']} launched, {m['replies']} replies, {m['positive']} positive, "
          f"{m['bookings']} booked. {tips[0]}\nSelf-healing: {heal}")
    return {"launched": m["launched"], "replies": m["replies"], "positive": m["positive"],
            "bookings": m["bookings"]}


def incident_digest(since: datetime, until: datetime) -> str:
    """One line: what the self-healing layer did in the window."""
    from db import Incident
    with get_session() as s:
        rows = s.query(Incident).filter(Incident.last_seen >= since, Incident.last_seen < until).all()
        open_now = s.query(Incident).filter(Incident.status == "open").count()
    if not rows:
        return "nothing to report."
    auto = sum(1 for r in rows if r.status in ("auto_fixed", "resolved"))
    kinds = Counter(r.kind for r in rows)
    top = ", ".join(f"{k} x{v}" for k, v in kinds.most_common(4))
    return f"{len(rows)} problems ({auto} handled automatically), {open_now} still need you. Top: {top}."


def stale_agents(now: datetime | None = None) -> dict[str, str]:
    now = now or datetime.utcnow()
    stale = {}
    with get_session() as s:
        for agent, max_h in EXPECTED_MAX_AGE_H.items():
            last = (s.query(AgentRun).filter_by(agent=agent, ok=True)
                    .order_by(AgentRun.finished_at.desc()).first())
            if last is None or last.finished_at is None:
                if now - STARTED_AT > timedelta(hours=max_h):
                    stale[agent] = "never succeeded"
            elif now - last.finished_at > timedelta(hours=max_h):
                stale[agent] = f"last ok {last.finished_at:%Y-%m-%d %H:%M} UTC (>{max_h}h ago)"
    return stale


@tracked("09_health")
def health() -> dict:
    stale = stale_agents()          # the healer (agent 10) acts on these and escalates
    if get_config().sheet_id:
        ws = SheetsClient().tab("Health", ["Agent", "Status"])
        ws.clear()
        ws.update("A1", [["Agent", "Status", "Checked (UTC)"]] +
                  [[a, stale.get(a, "ok"), f"{datetime.utcnow():%Y-%m-%d %H:%M}"] for a in EXPECTED_MAX_AGE_H],
                  value_input_option="RAW")
    return {"stale": len(stale)}
