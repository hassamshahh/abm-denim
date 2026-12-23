"""Agent 07: Sender + LinkedIn queue.

launch(): approved sequences -> Instantly. Every launch re-checks, at send time:
  - contact is_sendable (verified `valid` within VERIFY_MAX_AGE_DAYS)   [the send gate]
  - email/domain not in suppressions
  - final copy still passes the guardrails
  - sender name + postal address configured (CAN-SPAM footer)
  - daily cap and per-account cap not exceeded; max 1 contact per account per run
  - ACCOUNT_CONTACT_GAP_DAYS (7) between sequences at the same company
  - catch-all contacts at most CATCHALL_MAX_SHARE (20%) of the daily cap
  - nobody at a company that has already replied or unsubscribed (any person, any answer):
    once a company answers, a human owns the conversation (audit 2026-12-22)
  - the `launch` pause switch (bounce brake / human) is off
Nothing is pushed unless EMAIL_AUTO_SEND=true (default: dry run that only counts).

linkedin_queue(): pushes due LinkedIn tasks (connect D2, DM D8) to a Sheet tab for a human
to send, and reads back DONE marks. The system never automates LinkedIn.
"""
import logging
from datetime import datetime, timedelta

from agents.common import tracked
from config import get_config
from db import (Account, Contact, LinkedInTask, Reply, Sequence, Suppression, get_session,
                is_catch_all_sendable, is_sendable)
from guardrails import lint_sequence
from integrations import instantly
from integrations.sheets import SheetsClient
from selfheal import paused, record, resolve

logger = logging.getLogger(__name__)

LI_TAB = "LinkedIn Queue"
LI_HEADERS = ["Task ID", "Due", "Kind", "Name", "Title", "Company", "LinkedIn URL", "Message",
              "DONE", "Status"]


def is_suppressed(email: str, account_domain: str, suppressed: set[str]) -> bool:
    email = (email or "").lower()
    domain = email.split("@")[-1]
    return email in suppressed or domain in suppressed or (account_domain or "").lower() in suppressed


def catchall_daily_cap() -> int:
    cfg = get_config()
    return int(cfg.daily_launch_cap * cfg.catchall_max_share) if cfg.allow_catchall else 0


def eligible(seq: Sequence, contact: Contact, account: Account, suppressed: set[str],
             launched_for_account: int, last_launch_for_account: datetime | None = None,
             catchall_today: int = 0, now: datetime | None = None,
             company_replied: bool = False) -> str | None:
    """Return None if sendable, else the reason it is blocked."""
    cfg = get_config()
    now = now or datetime.utcnow()
    if not is_sendable(contact):
        return "not_sendable"
    if is_suppressed(contact.email, account.domain, suppressed):
        return "suppressed"
    if company_replied:
        return "company_replied"
    if launched_for_account >= cfg.max_contacts_per_account:
        return "account_cap"
    if last_launch_for_account and now - last_launch_for_account < timedelta(days=cfg.account_contact_gap_days):
        return "account_gap"
    if contact.verify_status != "valid" and is_catch_all_sendable(contact) \
            and catchall_today >= catchall_daily_cap():
        return "catchall_cap"
    if lint_sequence(seq.final_steps or {}):
        return "lint"
    return None


def replied_account_ids(s) -> set[int]:
    """Accounts where anyone replied or unsubscribed (bounces do not count)."""
    rows = (s.query(Contact.account_id).join(Reply, Reply.contact_id == Contact.id)
            .filter(Reply.kind.in_(["reply", "unsubscribe"])).distinct())
    return {aid for (aid,) in rows}


def _create_linkedin_tasks(s, seq: Sequence, contact: Contact, now: datetime) -> int:
    if not contact.linkedin_url:
        return 0
    steps = seq.final_steps
    s.add(LinkedInTask(contact_id=contact.id, kind="connect", due_date=now + timedelta(days=1),
                       text=steps["li_connect"]))
    s.add(LinkedInTask(contact_id=contact.id, kind="dm", due_date=now + timedelta(days=8),
                       text=steps["li_dm"]))
    return 2


@tracked("07_sender")
def launch(adder=instantly.add_lead) -> dict:
    cfg = get_config()
    stats = {"approved_waiting": 0, "launched": 0, "blocked": 0, "errors": 0, "li_tasks": 0,
             "dry_run": not cfg.email_auto_send, "blocked_reasons": {}}
    now = datetime.utcnow()
    day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)

    with get_session() as s:
        suppressed = {v.value.lower() for v in s.query(Suppression)}
        launched_today = s.query(Sequence).filter(Sequence.launched_at >= day_start).count()
        catchall_today = (s.query(Sequence).join(Contact, Contact.id == Sequence.contact_id)
                          .filter(Sequence.launched_at >= day_start,
                                  Contact.verify_status == "catch_all").count())
        queue = (s.query(Sequence, Contact, Account)
                 .join(Contact, Contact.id == Sequence.contact_id)
                 .join(Account, Account.id == Contact.account_id)
                 .filter(Sequence.state == "approved")
                 .order_by(Account.score.desc(), Contact.id, Sequence.approved_at).all())
        stats["approved_waiting"] = len(queue)

        if (why := paused("launch")):
            stats["paused"] = why
            return stats                                   # bounce brake or a human paused launches
        if not cfg.email_auto_send:
            return stats                                   # dry run: count only
        if not (cfg.sender_name and cfg.sender_postal_address):
            raise RuntimeError("SENDER_NAME and SENDER_POSTAL_ADDRESS are required to launch")
        replied = replied_account_ids(s)

        per_account: dict[int, int] = {}
        last_launch: dict[int, datetime] = {}
        for aid, at in s.query(Contact.account_id, Sequence.launched_at).join(
                Sequence, Sequence.contact_id == Contact.id).filter(Sequence.state == "launched"):
            per_account[aid] = per_account.get(aid, 0) + 1
            if at and (aid not in last_launch or at > last_launch[aid]):
                last_launch[aid] = at
        touched_this_run: set[int] = set()

        for seq, contact, account in queue:
            if launched_today >= cfg.daily_launch_cap:
                break
            if account.id in touched_this_run:
                continue                                   # one contact per account per run
            reason = eligible(seq, contact, account, suppressed, per_account.get(account.id, 0),
                              last_launch.get(account.id), catchall_today, now,
                              company_replied=account.id in replied)
            if reason:
                stats["blocked"] += 1
                stats["blocked_reasons"][reason] = stats["blocked_reasons"].get(reason, 0) + 1
                logger.info("Blocked seq %s: %s", seq.id, reason)
                if reason == "company_replied":
                    seq.state = "held"                     # off the queue; visible on the account page
                continue
            parts = (contact.name or "").split()
            try:
                adder(contact.email, parts[0] if parts else "", " ".join(parts[1:]),
                      account.name or account.domain, seq.final_steps)
            except Exception as e:
                stats["errors"] += 1
                stats["last_error"] = str(e)[:200]
                logger.error("Launch failed for seq %s: %s", seq.id, e)
                continue
            seq.state, seq.launched_at = "launched", now
            stats["li_tasks"] += _create_linkedin_tasks(s, seq, contact, now)
            stats["launched"] += 1
            launched_today += 1
            touched_this_run.add(account.id)
            per_account[account.id] = per_account.get(account.id, 0) + 1
            last_launch[account.id] = now
            if contact.verify_status == "catch_all":
                catchall_today += 1

    if stats["errors"]:
        record("launch_errors", "Instantly", detail=f"{stats['errors']} lead(s) rejected, {stats['launched']} "
               f"launched. Last error: {stats.get('last_error', '')}")
    elif stats["launched"]:
        resolve("launch_errors", "Instantly", "auto: launches went through")
    if stats["errors"] and not stats["launched"]:
        raise RuntimeError(f"All {stats['errors']} launch attempts failed (check Instantly config)")
    return stats


@tracked("07_linkedin_queue")
def linkedin_queue() -> dict:
    stats = {"pushed": 0, "done": 0}
    if not get_config().sheet_id:        # the dashboard reads due tasks straight from the DB
        return {**stats, "skipped": "no sheet configured (use the dashboard)"}
    sheets = SheetsClient()
    ws = sheets.tab(LI_TAB, LI_HEADERS)
    now = datetime.utcnow()

    with get_session() as s:
        due = (s.query(LinkedInTask).filter(LinkedInTask.status == "pending",
                                            LinkedInTask.sheet_pushed.is_(False),
                                            LinkedInTask.due_date <= now).all())
        rows = []
        for t in due:
            c = s.get(Contact, t.contact_id)
            a = s.get(Account, c.account_id)
            rows.append([t.id, t.due_date.strftime("%Y-%m-%d"), t.kind, c.name or "", c.title or "",
                         a.name or a.domain, c.linkedin_url or "", t.text, "", "pending"])
            t.sheet_pushed = True
        if rows:
            ws.append_rows(rows, value_input_option="RAW")
            sheets.dropdown(ws, LI_HEADERS.index("DONE"), ["Done", "Skip"])
            stats["pushed"] = len(rows)

    for i, rec in enumerate(ws.get_all_records()):
        mark = str(rec.get("DONE", "")).strip().lower()
        if not mark or str(rec.get("Status", "")).lower().startswith("synced"):
            continue
        with get_session() as s:
            t = s.get(LinkedInTask, int(rec["Task ID"]))
            if t:
                t.status = "done"
                stats["done"] += 1
        ws.update_cell(i + 2, LI_HEADERS.index("Status") + 1, f"synced: {mark}")
    return stats
