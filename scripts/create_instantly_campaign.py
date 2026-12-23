"""One-off: create the ABM Denim Instantly campaign as a DRAFT (never activates it).

  python scripts/create_instantly_campaign.py            # create, print the id
  python scripts/create_instantly_campaign.py --dry-run  # print the payload only

Each lead carries its own copy in custom variables (see integrations/instantly.py), so the
campaign templates are just {{subject_1}} / {{body_N}}{{footer}}. Follow-ups have an empty
subject so they thread under email 1. Schedule: Mon-Fri 09:00-16:00 US Eastern
(Instantly's enum has America/Detroit, not America/New_York; same zone).
"""
import json
import os
import sys

import httpx

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from config import get_config  # noqa: E402

INBOXES = ["ayra@getabmdenim.com", "ayra.haider@getabmdenim.com",
           "ayra@abmdenimusa.com", "ayra.haider@abmdenimusa.com"]


def step(delay_days: int, subject: str, body: str) -> dict:
    return {"type": "email", "delay": delay_days, "delay_unit": "days",
            "variants": [{"subject": subject, "body": body}]}


def payload() -> dict:
    cfg = get_config()
    return {
        "name": "ABM Denim - Order Ten (US men's denim brands)",
        "campaign_schedule": {"schedules": [{
            "name": "US Eastern business hours",
            "timing": {"from": "09:00", "to": "16:00"},
            "days": {"0": False, "1": True, "2": True, "3": True, "4": True, "5": True, "6": False},
            "timezone": "America/Detroit",
        }]},
        # delay = days to wait before the NEXT step: D1 -> D4 -> D9 -> D16
        "sequences": [{"steps": [
            step(3, "{{subject_1}}", "{{body_1}}{{footer}}"),
            step(5, "", "{{body_2}}{{footer}}"),
            step(7, "", "{{body_3}}{{footer}}"),
            step(0, "", "{{body_4}}{{footer}}"),
        ]}],
        "email_list": INBOXES,
        "daily_limit": 60,                       # emails/day across the campaign (new + follow-ups)
        "daily_max_leads": cfg.daily_launch_cap,  # new people/day; our sender caps this too
        "stop_on_reply": True,
        "stop_on_auto_reply": False,             # out-of-office should not end the sequence
        "stop_for_company": True,                # a reply from anyone at the company stops the rest
        "link_tracking": False,                  # tracking hurts deliverability on new domains
        "open_tracking": False,
        "text_only": True,                       # plain text, reads like one person writing
        "insert_unsubscribe_header": True,       # one-click unsubscribe header (Gmail/Yahoo rules)
        "allow_risky_contacts": True,            # we verify ourselves; catch-alls are capped in code
        "email_gap": 10,
        "random_wait_max": 5,
        "prioritize_new_leads": False,
    }


if __name__ == "__main__":
    body = payload()
    if "--dry-run" in sys.argv:
        print(json.dumps(body, indent=2)); sys.exit()
    key = get_config().instantly_api_key
    r = httpx.post("https://api.instantly.ai/api/v2/campaigns", json=body, timeout=30,
                   headers={"Authorization": f"Bearer {key}"})
    print(r.status_code)
    data = r.json()
    if r.status_code >= 300:
        print(json.dumps(data)[:800]); sys.exit(1)
    print(json.dumps({k: data.get(k) for k in ("id", "name", "status", "email_list", "daily_limit",
                                                 "text_only", "stop_on_reply")}, indent=1))
