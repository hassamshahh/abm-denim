"""Agent 10: Healer (self-healing watchdog). Runs every 30 minutes.

Looks at the whole system, fixes what is safe to fix on its own, logs everything to the
incident log (selfheal.py) and escalates what needs a human. Each check is independent:
one check crashing never stops the others.

  config        required settings present (fails closed if not)        -> config_missing
  bounce_brake  7-day bounce rate over BOUNCE_PAUSE_RATE, or 5+ bounces in 24h
                -> pauses launches (never resumes on its own)          -> bounce_brake
  agents        stale agents: re-runs free agents now, catches up a missed daily sourcing
                run (once per 20h), escalates the rest                 -> agent_stale
  replies       hot replies unanswered for 24h                         -> hot_reply_waiting
  webhooks      launches happening but no Instantly events for 10 days -> webhook_silence
  yield         scoring qualifies nothing -> escalate with the reasons -> scoring_zero
                Google never yields while Apollo does -> pause Google  -> source_paused
  launches      approved sequences stuck while sending is live         -> approved_stuck

Limits: never changes code, never loosens a guardrail or threshold, never resumes anything a
pause switch stopped, never spends beyond what the normal schedule would.
"""
import logging
import os
from collections import Counter
from datetime import datetime, timedelta

from agents import agent_09_report
from agents.agent_08_replies import HOT
from agents.common import tracked
from config import get_config
from db import Account, Reply, Sequence, get_session, kv_get, kv_set
from selfheal import pause, paused, record, resolve

logger = logging.getLogger(__name__)

# agent run name -> main.AGENTS key. Only agents that are free (or are the scheduled spend
# anyway) may be re-run by the healer.
SAFE_RERUN = {"03_scorer": "scorer", "06_approval": "approval", "08_replies": "replies", "11_backup": "backup"}
CATCHUP = {"01_sourcer": "sourcer"}
CATCHUP_EVERY_H = 20
BOUNCE_24H_MAX = 5
WEBHOOK_SILENT_DAYS = 10
WEBHOOK_MIN_LAUNCHED = 30
YIELD_MIN_JUDGED = 30
GOOGLE_MIN_JUDGED = 40


def _run_agent(cli_name: str) -> dict:
    from main import AGENTS          # lazy: main imports this module
    return AGENTS[cli_name]()


# ---------- checks ----------
def check_config(now: datetime) -> str:
    cfg = get_config()
    missing = []
    if not cfg.alert_webhook_url:
        missing.append(("ALERT_WEBHOOK_URL", "escalations only reach the logs and the dashboard"))
    if cfg.email_auto_send and not (cfg.sender_name and cfg.sender_postal_address):
        missing.append(("SENDER_NAME / SENDER_POSTAL_ADDRESS", "sending is on but the sender refuses to launch"))
    if not cfg.millionverifier_key and not cfg.reoon_key:
        missing.append(("MILLIONVERIFIER_API_KEY / REOON_API_KEY", "no email can be verified, so none is sent"))
    if not cfg.instantly_webhook_secret:
        missing.append(("INSTANTLY_WEBHOOK_SECRET", "replies, bounces and unsubscribes are rejected"))
    if cfg.database_url.startswith("postgresql") and not os.getenv("BACKUP_DIR") and not os.path.isdir("/data"):
        missing.append(("Backup volume (/data)", "nightly backups are written to temporary disk and lost on redeploy"))
    names = {n for n, _ in missing}
    for name, why in missing:
        record("config_missing", name, detail=f"{name} is not set: {why}.",
               severity="critical" if "SENDER" in name and cfg.email_auto_send else None)
    with get_session() as s:
        from db import Incident
        for inc in s.query(Incident).filter(Incident.kind == "config_missing", Incident.status != "resolved"):
            if inc.subject not in names:
                inc.status, inc.resolved_at, inc.resolution = "resolved", now, "auto: setting is now present"
    return f"{len(missing)} missing"


def check_bounces(now: datetime) -> str:
    cfg = get_config()
    with get_session() as s:
        launched_7d = s.query(Sequence).filter(Sequence.launched_at >= now - timedelta(days=7)).count()
        bounces_7d = s.query(Reply).filter(Reply.kind == "bounce", Reply.received_at >= now - timedelta(days=7)).count()
        bounces_24h = s.query(Reply).filter(Reply.kind == "bounce", Reply.received_at >= now - timedelta(hours=24)).count()
    rate = bounces_7d / launched_7d if launched_7d else 0.0
    reason = None
    if launched_7d >= cfg.bounce_min_sample and rate > cfg.bounce_pause_rate:
        reason = f"7-day bounce rate {rate:.1%} ({bounces_7d}/{launched_7d}) is above {cfg.bounce_pause_rate:.0%}"
    elif bounces_24h >= BOUNCE_24H_MAX:
        reason = f"{bounces_24h} bounces in the last 24 hours"
    if reason is None:
        return f"ok ({bounces_7d}/{launched_7d})"
    if pause("launch", f"bounce brake: {reason}"):
        record("bounce_brake", "launches", detail=reason)
    return f"PAUSED: {reason}"


def _system_age(now: datetime) -> timedelta:
    from db import AgentRun
    with get_session() as s:
        first = s.query(AgentRun.started_at).order_by(AgentRun.started_at).first()
    return now - first[0] if first and first[0] else timedelta(0)


def check_agents(now: datetime, rerun=_run_agent) -> str:
    stale = agent_09_report.stale_agents(now)
    fixed, escalated = [], []
    for agent, why in stale.items():
        if paused(f"agent:{agent}"):
            continue                                       # the pause is its own open incident
        if agent in SAFE_RERUN:
            out = rerun(SAFE_RERUN[agent])
            record("agent_stale", agent, detail=why, action=f"Re-ran {agent} now: {str(out)[:200]}")
            fixed.append(agent)
        elif agent in CATCHUP:
            key = f"catchup:{agent}"
            with get_session() as s:
                last = kv_get(s, key)
            if last and now - datetime.fromisoformat(last) < timedelta(hours=CATCHUP_EVERY_H):
                record("agent_stale", agent, detail=why, action="Already caught up once today; waiting for the next run.")
                escalated.append(agent)
                continue
            with get_session() as s:
                kv_set(s, key, now.isoformat())
            out = rerun(CATCHUP[agent])
            record("agent_stale", agent, detail=why, action=f"Caught up the missed run now: {str(out)[:200]}")
            fixed.append(agent)
        else:
            record("agent_stale", agent, detail=why)
            escalated.append(agent)
    for agent in agent_09_report.EXPECTED_MAX_AGE_H:
        if agent not in stale:
            resolve("agent_stale", agent, "auto: agent is running on schedule again")
    return f"stale={len(stale)} rerun={fixed} escalated={escalated}"


def check_replies(now: datetime) -> str:
    with get_session() as s:
        waiting = (s.query(Reply).filter(Reply.kind == "reply", Reply.category.in_(HOT),
                                         Reply.state == "processed",
                                         Reply.received_at < now - timedelta(hours=24)).all())
        open_ids = {f"reply {r.id}" for r in waiting}
        info = [(r.id, r.email, r.category, r.summary) for r in waiting]
        handled = [f"reply {r.id}" for r in s.query(Reply).filter(Reply.state == "handled", Reply.kind == "reply")
                   .order_by(Reply.id.desc()).limit(200)]
    for rid, email, cat, summary in info:
        record("hot_reply_waiting", f"reply {rid}", detail=f"{cat} from {email}: {summary or ''}")
    for subj in handled:
        if subj not in open_ids:
            resolve("hot_reply_waiting", subj, "auto: marked handled")
            resolve("reply_unclassified", subj, "auto: marked handled")
    return f"{len(info)} hot waiting"


def check_webhooks(now: datetime) -> str:
    since = now - timedelta(days=WEBHOOK_SILENT_DAYS)
    with get_session() as s:
        launched = s.query(Sequence).filter(Sequence.launched_at >= since).count()
        first = s.query(Sequence.launched_at).filter(Sequence.launched_at.isnot(None)) \
            .order_by(Sequence.launched_at).first()
        events = s.query(Reply).filter(Reply.received_at >= since).count()
    if launched >= WEBHOOK_MIN_LAUNCHED and first and now - first[0] >= timedelta(days=5) and events == 0:
        record("webhook_silence", "Instantly", detail=f"{launched} sequences launched in {WEBHOOK_SILENT_DAYS} days "
               "and not a single reply, bounce or unsubscribe event arrived.")
        return "SILENT"
    if events:
        resolve("webhook_silence", "Instantly", "auto: events are arriving again")
    return f"{events} events"


def check_yield(now: datetime) -> str:
    since = now - timedelta(days=30)
    with get_session() as s:
        judged = s.query(Account).filter(Account.score.isnot(None), Account.created_at >= since).all()
        rows = [(a.source, a.status, a.score, bool(a.burned_signals), a.mens_jeans_core, a.segment,
                 a.est_pcs_per_run, list(a.disqualifiers or [])) for a in judged]
    if len(rows) < YIELD_MIN_JUDGED:
        return f"{len(rows)} judged (need {YIELD_MIN_JUDGED})"
    good = {"qualified", "enriched"}
    by_src: dict[str, list[int]] = {}
    for src, status, *_ in rows:
        t = by_src.setdefault(src, [0, 0])
        t[0] += 1
        t[1] += status in good
    qualified = sum(q for _, q in by_src.values())
    out = f"qualified {qualified}/{len(rows)}"

    if qualified == 0:
        dq = Counter(d for r in rows for d in r[7])
        clean = [r for r in rows if not r[7]]
        avg = round(sum(r[2] for r in clean) / len(clean)) if clean else 0
        detail = (f"Last 30 days: {len(rows)} accounts scored, 0 qualified. "
                  f"Disqualified: {dict(dq.most_common(5)) or 'none'}. "
                  f"Of the {len(clean)} not disqualified: average score {avg} (pass mark "
                  f"{get_config().min_account_score} on the scaled 90-pt scale), "
                  f"{sum(r[3] for r in clean)} had a burned signal, {sum(bool(r[4]) for r in clean)} were "
                  f"men's-jeans core, {sum(bool(r[5]) for r in clean)} had a segment, "
                  f"{sum(r[6] is not None for r in clean)} had a size estimate. The 25-pt import signal "
                  f"needs a customs-data source (APIFY_ACTOR_IMPORTS), which is not configured.")
        record("scoring_zero", "account scoring", detail=detail)
    else:
        resolve("scoring_zero", "account scoring", "auto: accounts are qualifying again")

    g = by_src.get("google")
    others_ok = any(q for src, (_, q) in by_src.items() if src != "google")
    if g and g[0] >= GOOGLE_MIN_JUDGED and g[1] == 0 and others_ok and not paused("source:google"):
        if pause("source:google", f"0 qualified from {g[0]} Google accounts in 30 days"):
            record("source_paused", "google", detail=f"Google search produced {g[0]} scored accounts and 0 qualified "
                   f"in 30 days, while other sources did qualify brands: {by_src}.")
        out += " google paused"
    return out


def check_launches(now: datetime) -> str:
    cfg = get_config()
    if not cfg.email_auto_send or paused("launch"):
        return "n/a"
    with get_session() as s:
        stuck = s.query(Sequence).filter(Sequence.state == "approved",
                                         Sequence.approved_at < now - timedelta(days=3)).count()
    if stuck:
        record("approved_stuck", "launch queue", detail=f"{stuck} approved sequence(s) waiting over 3 days.")
    else:
        resolve("approved_stuck", "launch queue", "auto: queue is moving")
    return f"{stuck} stuck"


def check_inboxes(now: datetime) -> str:
    """Instantly inbox status/warmup health + sending-domain DNS. Free, cached reads."""
    import inboxes
    cfg = get_config()
    if not cfg.instantly_api_key:
        return "n/a"
    snap = inboxes.snapshot("7d")
    bad = dict(inboxes.problems(snap["inboxes"]))
    for i in snap["inboxes"]:
        if i["email"] in bad:
            record("inbox_problem", i["email"], detail=f"{i['email']}: {bad[i['email']]}.")
        else:
            resolve("inbox_problem", i["email"], "auto: inbox healthy again")
    dns_bad = 0
    for dom, ibs in snap["domains"].items():
        issues = inboxes.dns_problems(dom, ibs[0]["provider"])
        if issues:
            dns_bad += 1
            record("domain_dns", dom, detail=f"{dom}: " + "; ".join(issues))
        else:
            resolve("domain_dns", dom, "auto: DNS records present again")
    usable = [i for i in snap["inboxes"] if i["email"] not in bad]
    if cfg.email_auto_send and snap["inboxes"] and not usable and not paused("launch"):
        if pause("launch", "no healthy sending inbox in Instantly"):
            record("inbox_problem", "all inboxes", detail="Every sending inbox has a problem, so launches are paused.")
    return f"{len(usable)}/{len(snap['inboxes'])} inboxes ok, {dns_bad} domain(s) with DNS issues"


CHECKS = [check_config, check_bounces, check_agents, check_replies, check_webhooks, check_yield, check_launches,
          check_inboxes]


@tracked("10_healer")
def run(now: datetime | None = None) -> dict:
    now = now or datetime.utcnow()
    stats = {}
    for chk in CHECKS:
        name = chk.__name__.removeprefix("check_")
        try:
            stats[name] = chk(now)
        except Exception as e:                       # one broken check never stops the rest
            logger.exception("Healer check %s crashed", name)
            stats[name] = f"error: {type(e).__name__}: {str(e)[:120]}"
    return stats
