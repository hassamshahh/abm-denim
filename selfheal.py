"""Self-healing core: incident log, escalation policy, pause switches.

Every agent reports problems here instead of shouting into the logs:

    record("account_parked", acc.domain, detail="crawl failed 3x", action="Rejected the account")

What happens next is decided by PLAYBOOK[kind]:
  * the incident is stored (table `incidents`), or an existing one for the same kind+subject
    has its count bumped: the log you read later on the dashboard's Self-healing page
  * `auto_fixed` incidents are only logged; `open` ones need a human
  * escalation (an alert to ALERT_WEBHOOK_URL) happens when the problem is critical, needs a
    human, or has repeated `escalate_after` times, and at most once per `reescalate_hours`
  * when a human resolves an incident they can write what fixed it; the next escalation of
    the same kind quotes that note ("last time this was fixed by ..."): the system's memory

Pause switches live in the kv table as `pause:<name>` (names: `launch`, `agent:<run name>`,
`source:<source>`). The system may pause things on its own (bounce brake, circuit breaker,
low-yield source) but NEVER resumes them: only a human does that, from the dashboard.

Hard limits on self-healing: it never changes code, never loosens a guardrail, never sends
an email, and never spends money that the normal schedule would not have spent.
"""
import logging
from datetime import datetime, timedelta

import httpx

from config import get_config
from db import KV, Incident, get_session, kv_delete, kv_get, kv_set

logger = logging.getLogger(__name__)

# needs_human: the incident stays `open` until a human resolves it.
# escalate_after: alert once the same problem has been seen this many times (None = never).
PLAYBOOK: dict[str, dict] = {
    "agent_failed": {
        "title": "Agent run failed", "severity": "warn", "needs_human": False, "escalate_after": 3,
        "auto": "Logged the error. The next scheduled run retries. A paid agent that fails 5 times in a "
                "row is paused so it cannot burn credits in a loop.",
        "you": "Open Health, read the error. Fix the key, credit or setting it names."},
    "agent_paused": {
        "title": "Agent paused by circuit breaker", "severity": "critical", "needs_human": True, "escalate_after": 1,
        "auto": "Paused the agent after repeated failures so it stops spending money.",
        "you": "Fix the cause (see the agent_failed entry), then press Resume on the Self-healing page."},
    "agent_stale": {
        "title": "Agent has not succeeded on schedule", "severity": "warn", "needs_human": False, "escalate_after": 2,
        "auto": "Re-ran free agents right away and caught up a missed daily sourcing run (once a day).",
        "you": "If it keeps happening, check Railway is running and look at Health for errors."},
    "bounce_brake": {
        "title": "Bounce brake: launches paused", "severity": "critical", "needs_human": True, "escalate_after": 1,
        "auto": "Stopped pushing new leads to Instantly. Sequences already running are untouched.",
        "you": "Check which emails bounced and why (verifier, catch-alls, one bad domain). In Instantly, "
               "consider pausing the campaign too. Resume launches on the Self-healing page when fixed."},
    "inbox_problem": {
        "title": "Sending inbox needs attention", "severity": "warn", "needs_human": True, "escalate_after": 1,
        "auto": "Spotted it on the 30-minute Instantly check. If no inbox at all can send, launches are paused "
                "so leads are not queued into a campaign that cannot send.",
        "you": "Open Inboxes. In Instantly, reconnect the inbox (connection/sending error), turn warmup back on, "
               "or rest it if health is low. Do not add it to the campaign until health is back over 90%."},
    "domain_dns": {
        "title": "Sending domain DNS record missing", "severity": "critical", "needs_human": True, "escalate_after": 1,
        "auto": "Checked MX, SPF, DKIM and DMARC through public DNS (hourly).",
        "you": "Restore the record at your DNS host (Cloudflare). Mail without SPF/DKIM/DMARC goes to spam."},
    "launch_errors": {
        "title": "Instantly rejected launches", "severity": "warn", "needs_human": False, "escalate_after": 1,
        "auto": "Left the sequences approved so the next launch slot retries them.",
        "you": "Check INSTANTLY_API_KEY, the campaign ID and that the campaign still exists."},
    "account_parked": {
        "title": "Account analysis kept failing", "severity": "info", "needs_human": False, "escalate_after": None,
        "auto": "Stopped retrying after 3 attempts and rejected the account (analysis_failed), so it "
                "no longer costs a crawl and a Claude call every hour.",
        "you": "Nothing. If a good brand ends up here, check its website manually."},
    "enrich_parked": {
        "title": "Contact lookup kept failing", "severity": "info", "needs_human": False, "escalate_after": None,
        "auto": "Stopped retrying the account after 3 attempts. Contacts already bought are kept.",
        "you": "Nothing, unless it happens to many accounts (then check Apollo)."},
    "apollo_credits": {
        "title": "Apollo is out of credits", "severity": "critical", "needs_human": True, "escalate_after": 1,
        "auto": "Stopped enrichment for the run. Qualified accounts stay queued; contacts already "
                "revealed are kept and never bought twice.",
        "you": "Top up or upgrade Apollo. Enrichment resumes by itself within the hour."},
    "apollo_plan": {
        "title": "Apollo plan does not allow API search", "severity": "info", "needs_human": False,
        "escalate_after": 7, "reescalate_hours": 168,
        "auto": "Skipped Apollo for the run; everything stays queued.",
        "you": "Expected until the Apollo upgrade. After upgrading, this should stop by itself."},
    "verifier_errors": {
        "title": "Email verifier failing", "severity": "warn", "needs_human": False, "escalate_after": 2,
        "auto": "Left those emails unverified (so they are never sent) and retries them every run.",
        "you": "Check MillionVerifier / Reoon credits and keys."},
    "draft_parked": {
        "title": "Could not write a usable sequence", "severity": "info", "needs_human": False, "escalate_after": None,
        "auto": "Stopped retrying after 3 tries and put it under Approvals > Write by hand.",
        "you": "Write or fix the copy on the Approvals page if the contact is worth it."},
    "source_failed": {
        "title": "A sourcing source failed", "severity": "warn", "needs_human": False, "escalate_after": 2,
        "auto": "Skipped that source today; the other sources still ran.",
        "you": "If it repeats, check the Apify actor / token named in the detail."},
    "source_paused": {
        "title": "Low-yield source paused", "severity": "warn", "needs_human": False, "escalate_after": 1,
        "auto": "Paused a source that produced plenty of accounts but zero qualified ones while another "
                "source did qualify brands, to stop paying for it.",
        "you": "Nothing required. Resume it on the Self-healing page if you want it back."},
    "scoring_zero": {
        "title": "Scoring is rejecting every account", "severity": "warn", "needs_human": True, "escalate_after": 1,
        "auto": "Nothing automatic: the threshold is a business decision. The detail shows why accounts miss.",
        "you": "Review the breakdown and decide whether to lower MIN_ACCOUNT_SCORE or change the weights."},
    "spend_cap": {
        "title": "Daily analysis cap reached", "severity": "info", "needs_human": False, "escalate_after": None,
        "auto": "Stopped analysing new accounts until tomorrow (PAIN_DAILY_CAP).",
        "you": "Nothing. Raise PAIN_DAILY_CAP if the backlog keeps growing and the yield is good."},
    "hot_reply_waiting": {
        "title": "Hot reply waiting over 24h", "severity": "warn", "needs_human": True, "escalate_after": 1,
        "auto": "Reminder only.",
        "you": "Answer it from Instantly, then mark it handled on the Replies page."},
    "reply_unclassified": {
        "title": "Reply could not be classified", "severity": "warn", "needs_human": True, "escalate_after": 1,
        "auto": "Tried 3 times, then flagged it for you.",
        "you": "Read it on the Replies page and act on it by hand."},
    "webhook_silence": {
        "title": "No events from Instantly", "severity": "critical", "needs_human": True, "escalate_after": 1,
        "auto": "Nothing automatic. Replies, bounces and unsubscribes may be going unseen.",
        "you": "Check the Instantly webhooks still point at the Railway URL with the right secret."},
    "approved_stuck": {
        "title": "Approved sequences are not launching", "severity": "warn", "needs_human": False, "escalate_after": 2,
        "auto": "Nothing automatic; the sender logs why each one is blocked.",
        "you": "Check the daily cap, the bounce brake and the blocked reasons in the sender's last run."},
    "config_missing": {
        "title": "Important setting missing", "severity": "warn", "needs_human": True, "escalate_after": 1,
        "auto": "Fell back to the safe behaviour (fail closed).",
        "you": "Set the variable named in the detail on Railway."},
}
_DEFAULT = {"title": "Problem", "severity": "warn", "needs_human": False, "escalate_after": 3,
            "auto": "Logged.", "you": "Check the detail."}
REESCALATE_HOURS = 12      # repeat an alert for the same problem at most this often
MERGE_DAYS = 7             # a repeat within this window bumps the existing row


def alert(message: str) -> bool:
    """Send one message to ALERT_WEBHOOK_URL (Slack / Discord / any JSON webhook). Never raises."""
    url = get_config().alert_webhook_url
    logger.error("ALERT: %s", message)
    if not url:
        return False
    try:
        text = f"[ABM Denim] {message}"
        # Slack incoming webhooks take {"text"}; Discord takes {"content"} (max 2000 chars).
        body = {"text": text} if "hooks.slack.com" in url else {"text": text, "content": text[:1990]}
        r = httpx.post(url, json=body, timeout=10)
        if r.status_code >= 300:
            logger.warning("Alert webhook returned %s: %s", r.status_code, r.text[:200])
            return False
        return True
    except Exception as e:  # alerting must never crash an agent
        logger.warning("Alert webhook failed: %s", e)
        return False


def playbook(kind: str) -> dict:
    return {**_DEFAULT, **PLAYBOOK.get(kind, {})}


def _last_fix(s, kind: str) -> str | None:
    row = (s.query(Incident).filter(Incident.kind == kind, Incident.status == "resolved",
                                    Incident.resolution.isnot(None))
           .order_by(Incident.resolved_at.desc()).first())
    return row.resolution if row and row.resolution and not row.resolution.startswith("auto:") else None


def record(kind: str, subject: str = "", detail: str = "", action: str = "", severity: str | None = None,
           needs_human: bool | None = None, escalate_after: int | None = -1,
           now: datetime | None = None) -> int | None:
    """Log a problem; escalate per the playbook. Returns the incident id. Never raises."""
    try:
        return _record(kind, subject, detail, action, severity, needs_human, escalate_after, now)
    except Exception:                                  # the log must never break the caller
        logger.exception("Could not record incident %s/%s", kind, subject)
        return None


def _record(kind, subject, detail, action, severity, needs_human, escalate_after, now):
    pb = playbook(kind)
    now = now or datetime.utcnow()
    severity = severity or pb["severity"]
    needs_human = pb["needs_human"] if needs_human is None else needs_human
    esc_after = pb["escalate_after"] if escalate_after == -1 else escalate_after
    subject = (subject or "")[:160]
    action = action or pb["auto"]
    with get_session() as s:
        inc = (s.query(Incident).filter(Incident.kind == kind, Incident.subject == subject,
                                        Incident.status != "resolved",
                                        Incident.last_seen >= now - timedelta(days=MERGE_DAYS))
               .order_by(Incident.id.desc()).first())
        if inc is None:
            inc = Incident(kind=kind, subject=subject, count=0, first_seen=now)
            s.add(inc)
        inc.count = (inc.count or 0) + 1
        inc.last_seen, inc.severity = now, severity
        inc.detail, inc.action = (detail or "")[:4000], action[:2000]
        inc.status = "open" if needs_human else "auto_fixed"
        s.flush()
        due = severity == "critical" or needs_human or (esc_after is not None and inc.count >= esc_after)
        wait = timedelta(hours=pb.get("reescalate_hours", REESCALATE_HOURS))
        if due and (inc.escalated_at is None or now - inc.escalated_at >= wait):
            inc.escalated_at = now
            msg = (f"[{severity.upper()}] {pb['title']}{': ' + subject if subject else ''}"
                   f"{f' (seen {inc.count}x)' if inc.count > 1 else ''}\n{(detail or '')[:600]}\n"
                   f"System did: {action}\nYou: {pb['you']}")
            fix = _last_fix(s, kind)
            if fix:
                msg += f"\nLast time this was fixed by: {fix}"
            alert(msg)
        logger.warning("Incident %s %s/%s x%s: %s", severity, kind, subject, inc.count, (detail or "")[:200])
        return inc.id


def resolve(kind: str, subject: str | None = None, note: str = "auto: condition cleared",
            now: datetime | None = None) -> int:
    """Close unresolved incidents of a kind (optionally one subject). Returns how many."""
    try:
        with get_session() as s:
            q = s.query(Incident).filter(Incident.kind == kind, Incident.status != "resolved")
            if subject is not None:
                q = q.filter(Incident.subject == subject[:160])
            n = 0
            for inc in q:
                inc.status, inc.resolved_at, inc.resolution = "resolved", now or datetime.utcnow(), note[:300]
                n += 1
            return n
    except Exception:
        logger.exception("Could not resolve incidents %s/%s", kind, subject)
        return 0


def resolve_id(incident_id: int, note: str) -> bool:
    with get_session() as s:
        inc = s.get(Incident, incident_id)
        if inc is None or inc.status == "resolved":
            return False
        inc.status, inc.resolved_at = "resolved", datetime.utcnow()
        inc.resolution = (note or "resolved by hand").strip()[:300]
        return True


# ---------- pause switches ----------
def paused(name: str) -> str | None:
    """The reason `name` is paused, or None."""
    try:
        with get_session() as s:
            return kv_get(s, f"pause:{name}") or None
    except Exception:
        logger.exception("Could not read pause:%s", name)
        return None


def pause(name: str, reason: str) -> bool:
    """Pause `name`. Returns True if it was not already paused."""
    with get_session() as s:
        if kv_get(s, f"pause:{name}"):
            return False
        kv_set(s, f"pause:{name}", f"{reason[:200]} (since {datetime.utcnow():%Y-%m-%d %H:%M} UTC)")
        return True


def resume(name: str) -> bool:
    with get_session() as s:
        if not kv_get(s, f"pause:{name}"):
            return False
        kv_delete(s, f"pause:{name}")
        return True


def all_pauses() -> dict[str, str]:
    with get_session() as s:
        return {r.key[len("pause:"):]: r.value or "" for r in s.query(KV).filter(KV.key.like("pause:%"))}
