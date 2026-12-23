"""Instantly.ai client (API v2): add a lead with per-lead custom variables.

Campaign setup (manual, once, in Instantly): a 4-step sequence whose templates are
  step 1 subject {{subject_1}}   body {{body_1}}{{footer}}     (wait 0)
  step 2 (same thread, no subject)  {{body_2}}{{footer}}       (wait 3 days  -> D4)
  step 3 (same thread)              {{body_3}}{{footer}}       (wait 5 days  -> D9)
  step 4 (same thread)              {{body_4}}{{footer}}       (wait 7 days  -> D16)
so every lead carries its own copy. Endpoint/fields per Instantly v2 docs at time of
writing; verify with one test lead before enabling EMAIL_AUTO_SEND.
"""
import html
import logging

import httpx

from config import get_config

logger = logging.getLogger(__name__)
BASE = "https://api.instantly.ai/api/v2"


class InstantlyError(RuntimeError):
    pass


def build_footer() -> str:
    cfg = get_config()
    # The body is already signed with the sender's name, so the footer carries only the
    # company + postal address (CAN-SPAM) and the opt-out line.
    return (f"\n\n--\nABM Denim\n{cfg.sender_postal_address}\n"
            "If this isn't relevant, reply \"no\" and I won't email again.")


def as_html(text: str) -> str:
    """Instantly templates are HTML: escape, and keep our line breaks as <br/>."""
    return html.escape(text or "", quote=False).replace("\r\n", "\n").replace("\n", "<br/>")


def add_lead(email: str, first_name: str, last_name: str, company: str, steps: dict) -> None:
    cfg = get_config()
    if not cfg.instantly_api_key or not cfg.instantly_campaign_id:
        raise InstantlyError("INSTANTLY_API_KEY / INSTANTLY_CAMPAIGN_ID not set")
    payload = {
        "campaign": cfg.instantly_campaign_id,
        "email": email,
        "first_name": first_name,
        "last_name": last_name,
        "company_name": company,
        "skip_if_in_workspace": True,
        "custom_variables": {
            "subject_1": steps["subject_1"],
            "body_1": as_html(steps["body_1"]), "body_2": as_html(steps["body_2"]),
            "body_3": as_html(steps["body_3"]), "body_4": as_html(steps["body_4"]),
            "footer": as_html(build_footer()),
        },
    }
    r = httpx.post(f"{BASE}/leads", json=payload, timeout=30,
                   headers={"Authorization": f"Bearer {cfg.instantly_api_key}"})
    if r.status_code >= 300:
        raise InstantlyError(f"Instantly {r.status_code}: {r.text[:200]}")


# ---------- read-only stats (inboxes, warmup, campaign). No credits, no side effects. ----------
def _get(path: str, params: dict | None = None):
    cfg = get_config()
    if not cfg.instantly_api_key:
        raise InstantlyError("INSTANTLY_API_KEY not set")
    r = httpx.request("GET", f"{BASE}{path}", params=params, timeout=20,
                      headers={"Authorization": f"Bearer {cfg.instantly_api_key}"})
    if r.status_code >= 300:
        raise InstantlyError(f"Instantly {r.status_code}: {r.text[:200]}")
    return r.json()


def list_accounts() -> list[dict]:
    """Every sending inbox in the workspace (status, warmup_status, stat_warmup_score, daily_limit...)."""
    out, cursor = [], None
    for _ in range(20):                                  # 100 per page; 20 pages is far more than we use
        params = {"limit": 100}
        if cursor:
            params["starting_after"] = cursor
        d = _get("/accounts", params)
        out += d.get("items", [])
        cursor = d.get("next_starting_after")
        if not cursor:
            break
    return out


def warmup_analytics(emails: list[str]) -> dict:
    """{"email_date_data": {email: {YYYY-MM-DD: {sent, received, landed_inbox, landed_spam?}}},
        "aggregate_data": {email: {sent, received, landed_inbox, health_score}}} (since warmup start)."""
    cfg = get_config()
    if not emails:
        return {"email_date_data": {}, "aggregate_data": {}}
    r = httpx.post(f"{BASE}/accounts/warmup-analytics", json={"emails": emails}, timeout=30,
                   headers={"Authorization": f"Bearer {cfg.instantly_api_key}"})
    if r.status_code >= 300:
        raise InstantlyError(f"Instantly {r.status_code}: {r.text[:200]}")
    return r.json()


def get_campaign() -> dict:
    return _get(f"/campaigns/{get_config().instantly_campaign_id}")


def campaign_overview(start: str, end: str) -> dict:
    """Totals for our campaign between two YYYY-MM-DD dates (emails_sent_count, reply_count_unique,
    bounced_count, unsubscribed_count, new_leads_contacted_count, total_interested, ...)."""
    return _get("/campaigns/analytics/overview",
                {"id": get_config().instantly_campaign_id, "start_date": start, "end_date": end})


def campaign_daily(start: str, end: str) -> list[dict]:
    d = _get("/campaigns/analytics/daily",
             {"campaign_id": get_config().instantly_campaign_id, "start_date": start, "end_date": end})
    return d if isinstance(d, list) else d.get("items", [])
