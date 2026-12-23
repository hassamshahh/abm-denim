"""Agent 04: Contact Enricher + Verifier.

For `qualified` accounts: Apollo finds decision-makers (people only), reveals emails,
then every email passes the two-step verification gate. Contacts that fail stay in the
DB (so we never re-buy them) but are not sendable; LinkedIn URL is kept for the
LinkedIn queue.

Self-healing (audit 2026-12-22):
  * a failed reveal stops that account and leaves it `qualified`, so the person is retried
    (never saved without an email and forgotten); after ENRICH_MAX_ATTEMPTS it is parked
  * Apollo out of credits / plan problem stops the whole run and escalates once
  * a verifier outage leaves the email unverified (never sendable) and retries it next run;
    after VERIFY_MAX_ATTEMPTS it is parked as `unknown`
  * monthly re-verification only re-checks emails that could still be sent
"""
import logging
from datetime import datetime, timedelta

from agents.common import tracked
from config import get_config
from db import Account, Contact, Sequence, get_session, is_sendable
import leadinfo
from integrations import apollo_people
from integrations.verifier import verify_email
from selfheal import record, resolve

logger = logging.getLogger(__name__)

ENRICH_MAX_ATTEMPTS = 3
VERIFY_MAX_ATTEMPTS = 10
VERIFY_ERRORS_ESCALATE = 3     # per run
_CREDIT_HINTS = ("insufficient credit", "out of credit", "no credits", "credits exhausted", "quota")


def apollo_problem(e: Exception) -> str | None:
    """'plan' | 'credits' | 'rate_limit' for errors that will hit every account, else None."""
    msg = str(e).lower()
    if " 401" in msg or " 403" in msg or "not set" in msg:
        return "plan"
    if " 402" in msg or any(h in msg for h in _CREDIT_HINTS):
        return "credits"
    if " 429" in msg:
        return "rate_limit"
    return None


def _report_apollo(kind: str, e: Exception) -> None:
    if kind == "credits":
        record("apollo_credits", "Apollo", detail=str(e)[:300])
    elif kind == "plan":
        record("apollo_plan", "Apollo people search", detail=str(e)[:300])
    else:
        logger.warning("Apollo rate limit: stopping this run, next run continues (%s)", e)


def verify_into(c: Contact, stats: dict, now: datetime | None = None) -> None:
    res = verify_email(c.email)
    if res.error:
        c.verify_attempts = (c.verify_attempts or 0) + 1
        stats["verify_errors"] = stats.get("verify_errors", 0) + 1
        if c.verify_attempts < VERIFY_MAX_ATTEMPTS:
            c.verify_status = c.verify_status or "unknown"     # verified_at untouched: retried
            return
        res.status = "unknown"                                 # give up: park it
    c.verify_status, c.verify_provider, c.verified_at = res.status, res.provider, now or datetime.utcnow()


def _fail_account(s, acc: Account, e: Exception, stats: dict) -> None:
    acc.enrich_attempts = (acc.enrich_attempts or 0) + 1
    acc.last_error = str(e)[:300]
    if acc.enrich_attempts >= ENRICH_MAX_ATTEMPTS:
        has_contacts = s.query(Contact).filter_by(account_id=acc.id).count() > 0
        acc.status = "enriched" if has_contacts else "rejected"
        if not has_contacts:
            acc.disqualifiers = [*(acc.disqualifiers or []), "enrich_failed"]
        stats["parked"] += 1
        record("enrich_parked", acc.domain, detail=f"{acc.enrich_attempts} attempts. Last error: {e}"[:600],
               action=f"Stopped retrying; account set to {acc.status}.")


@tracked("04_enricher")
def run(limit: int = 30) -> dict:
    stats = {"accounts": 0, "contacts_new": 0, "valid": 0, "catch_all": 0, "dropped": 0,
             "reverified": 0, "retried_verify": 0, "verify_errors": 0, "apollo_errors": 0, "parked": 0}

    with get_session() as s:
        ids = [a.id for a in s.query(Account).filter_by(status="qualified")
               .order_by(Account.score.desc(), Account.id).limit(limit)]

    stop = False
    fresh: set[int] = set()            # verified in this run: not retried again in this run
    for aid in ids:
        if stop:
            break
        with get_session() as s:
            acc = s.get(Account, aid)
            existing = {c.apollo_id for c in acc.contacts if c.apollo_id}
            try:
                people = apollo_people.find_people(acc.domain)
            except apollo_people.ApolloError as e:
                stats["apollo_errors"] += 1
                logger.warning("Apollo search failed for %s: %s", acc.domain, e)
                if (kind := apollo_problem(e)):
                    _report_apollo(kind, e)
                    stop = True                      # every call would fail: account stays queued
                else:
                    _fail_account(s, acc, e, stats)
                continue
            failed = None
            added: list[Contact] = []
            for p in people:
                if p["apollo_id"] in existing:
                    continue
                try:
                    email, apollo_status, person = (*apollo_people.reveal_email(p["apollo_id"]), None)[:3]
                except apollo_people.ApolloError as e:
                    failed = e                       # not saved: this person is retried next run
                    break
                c = Contact(account_id=acc.id, name=p["name"], title=p["title"],
                            persona=p["persona"], linkedin_url=p["linkedin_url"],
                            apollo_id=p["apollo_id"], email=email, apollo_email_status=apollo_status,
                            verify_attempts=0)
                leadinfo.apply_person(c, p.get("raw"))       # search profile (no email)
                if person:                                   # full profile from the paid match
                    leadinfo.apply_person(c, person)
                    leadinfo.apply_org(acc, person.get("organization"))
                if c.email:
                    verify_into(c, stats)
                else:
                    c.verify_status = "unknown"      # Apollo has no email: kept so we never re-buy
                s.add(c)
                added.append(c)
                existing.add(p["apollo_id"])
                stats["contacts_new"] += 1
                key = c.verify_status if c.verify_status in ("valid", "catch_all") and c.verified_at else "dropped"
                stats[key] += 1
            s.flush()
            fresh.update(c.id for c in added)
            if failed is not None:
                stats["apollo_errors"] += 1
                logger.warning("Apollo reveal failed for %s: %s", acc.domain, failed)
                if (kind := apollo_problem(failed)):
                    _report_apollo(kind, failed)
                    stop = True
                else:
                    _fail_account(s, acc, failed, stats)
                continue
            stats["accounts"] += 1
            acc.status = "enriched"

    if stats["accounts"] and not stats["apollo_errors"]:
        resolve("apollo_credits")
        resolve("apollo_plan")

    _retry_unverified(stats, skip=fresh)
    _reverify_stale(stats)
    if stats["verify_errors"] >= VERIFY_ERRORS_ESCALATE:
        record("verifier_errors", "email verification",
               detail=f"{stats['verify_errors']} emails could not be verified this run (no provider answered).")
    elif stats["retried_verify"] and not stats["verify_errors"]:
        resolve("verifier_errors")
    return stats


def _retry_unverified(stats: dict, limit: int = 50, skip: set[int] | None = None) -> None:
    """Emails a verifier could not answer for: try again (they are never sendable meanwhile)."""
    skip = skip or set()
    with get_session() as s:
        for c in (s.query(Contact).filter(Contact.email.isnot(None), Contact.verified_at.is_(None))
                  .order_by(Contact.id).limit(limit + len(skip))):
            if c.id in skip:
                continue
            if stats.get("verify_errors", 0) >= VERIFY_ERRORS_ESCALATE * 2:
                break                                 # provider is down: stop hammering it
            verify_into(c, stats)
            stats["retried_verify"] += 1


def _reverify_stale(stats: dict, limit: int = 100) -> None:
    """Re-check emails older than VERIFY_MAX_AGE_DAYS, but only ones that could still be sent:
    valid / catch-all, and not already launched or rejected."""
    cutoff = datetime.utcnow() - timedelta(days=get_config().verify_max_age_days)
    with get_session() as s:
        done = {cid for (cid,) in s.query(Sequence.contact_id)
                .filter(Sequence.state.in_(["launched", "rejected"]))}
        for c in (s.query(Contact).filter(Contact.email.isnot(None), Contact.verified_at < cutoff,
                                          Contact.verify_status.in_(["valid", "catch_all"]))
                  .order_by(Contact.verified_at).limit(limit)):
            if c.id in done:
                continue
            verify_into(c, stats)
            stats["reverified"] += 1


def sendable_contacts() -> list[Contact]:
    """What the Sender (Agent 07) is allowed to email. Gate enforced in code."""
    with get_session() as s:
        return [c for c in s.query(Contact).filter(Contact.email.isnot(None)) if is_sendable(c)]
