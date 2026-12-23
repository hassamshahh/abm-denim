"""Google Postmaster Tools API v2 (read-only): how Gmail sees our sending domains.

Base https://gmailpostmastertools.googleapis.com/v2 (schema confirmed from Google's discovery
document 2026-12-23). Auth: OAuth refresh token for the Google account that verified the
domains in postmaster.google.com; scopes postmaster.domain (list domains) and
postmaster.traffic.readonly (stats + compliance). Run scripts/postmaster_auth.py once.

Gmail only reports a day once enough mail reached Gmail users; at low volume most days are
empty and the compliance verdict says MESSAGE_VOLUME_LOW. That is expected, not an error.
"""
import logging
import threading
import time
from datetime import date

import httpx

from config import get_config

logger = logging.getLogger(__name__)
BASE = "https://gmailpostmastertools.googleapis.com/v2"
SCOPES = ["https://www.googleapis.com/auth/postmaster.domain",
          "https://www.googleapis.com/auth/postmaster.traffic.readonly"]
# metric key -> (StandardMetric, label, is_rate)
METRICS = {
    "spam_rate": ("SPAM_RATE", "User-reported spam rate", True),
    "auth_rate": ("AUTH_SUCCESS_RATE", "Authentication pass rate", True),
    "error_rate": ("DELIVERY_ERROR_RATE", "Delivery error rate", True),
    "tls_rate": ("TLS_ENCRYPTION_RATE", "TLS encryption rate", True),
}
REQUIREMENTS = {"SPF": "SPF", "DKIM": "DKIM", "SPF_AND_DKIM": "SPF and DKIM", "DMARC_POLICY": "DMARC policy",
                "DMARC_ALIGNMENT": "DMARC alignment", "MESSAGE_FORMATTING": "Message format",
                "DNS_RECORDS": "DNS records", "ENCRYPTION": "Encryption",
                "USER_REPORTED_SPAM_RATE": "Spam rate", "ONE_CLICK_UNSUBSCRIBE": "One-click unsubscribe",
                "HONOR_UNSUBSCRIBE": "Honours unsubscribes"}
REASONS = {"MESSAGE_VOLUME_LOW": "Not enough mail to Gmail yet to judge", "SMTP_ERRORS_HIGH": "Many delivery errors",
           "SENDER_NOT_COMPLIANT": "Does not meet Gmail sender rules", "SPAM_RATE_HIGH": "Spam rate above 0.1%",
           "USER_FEEDBACK_NEGATIVE": "Recipients don't want this mail", "USER_FEEDBACK_LOW": "Recipients rarely engage",
           "USER_FEEDBACK_POSITIVE": "Recipients engage well"}

_tok = {"value": None, "exp": 0.0}
_lock = threading.Lock()


class PostmasterError(RuntimeError):
    pass


def configured() -> bool:
    c = get_config()
    return bool(c.postmaster_client_id and c.postmaster_client_secret and c.postmaster_refresh_token)


def _token() -> str:
    with _lock:
        if _tok["value"] and time.time() < _tok["exp"] - 60:
            return _tok["value"]
        c = get_config()
        r = httpx.post("https://oauth2.googleapis.com/token", timeout=20, data={
            "client_id": c.postmaster_client_id, "client_secret": c.postmaster_client_secret,
            "refresh_token": c.postmaster_refresh_token, "grant_type": "refresh_token"})
        if r.status_code >= 300:
            raise PostmasterError(f"Google sign-in refresh failed ({r.status_code}): "
                                  f"{r.json().get('error_description', r.text[:120]) if r.text else ''}")
        d = r.json()
        _tok["value"], _tok["exp"] = d["access_token"], time.time() + int(d.get("expires_in", 3600))
        return _tok["value"]


def _call(method: str, path: str, body: dict | None = None) -> dict:
    r = httpx.request(method, f"{BASE}/{path}", json=body, timeout=25,
                      headers={"Authorization": f"Bearer {_token()}"})
    if r.status_code >= 300:
        try:
            msg = r.json().get("error", {}).get("message", "")
        except Exception:
            msg = r.text[:150]
        raise PostmasterError(f"Postmaster {r.status_code}: {msg[:200]}")
    return r.json() if r.text else {}


def list_domains() -> list[dict]:
    """[{domain, verified, permission}] for every domain on the signed-in Postmaster account."""
    out, token = [], None
    for _ in range(10):
        d = _call("GET", "domains" + (f"?pageToken={token}" if token else ""))
        for x in d.get("domains", []):
            out.append({"domain": x.get("name", "").removeprefix("domains/"),
                        "verified": x.get("verificationState") == "VERIFIED",
                        "permission": x.get("permission")})
        token = d.get("nextPageToken")
        if not token:
            break
    return out


def compliance(domain: str) -> dict:
    """{status, reason, rows: [(label, status)]} from Gmail's sender-requirements check."""
    d = _call("GET", f"domains/{domain}/complianceStatus")
    data = d.get("complianceData") or {}
    v = data.get("deliverabilityStatusVerdict") or {}
    rows = [(REQUIREMENTS.get(r.get("requirement"), r.get("requirement")), (r.get("status") or {}).get("status"))
            for r in data.get("rowData", [])]
    for key, label in [("oneClickUnsubscribeVerdict", "One-click unsubscribe"),
                       ("honorUnsubscribeVerdict", "Honours unsubscribes")]:
        if data.get(key) and label not in {r[0] for r in rows}:
            rows.append((label, (data[key].get("status") or {}).get("status")))
    return {"status": (v.get("state") or {}).get("status"), "reason": v.get("reason"), "rows": rows}


def _val(v: dict):
    for k in ("doubleValue", "floatValue"):
        if k in v:
            return float(v[k])
    if "intValue" in v:
        return int(v["intValue"])
    return v.get("stringValue")


def _d(x: date) -> dict:
    return {"year": x.year, "month": x.month, "day": x.day}


def stats(domain: str, start: date, end: date) -> tuple[dict, list[str]]:
    """({YYYY-MM-DD: {metric_key: value}}, errors). One query per metric so one bad metric
    never hides the rest. Days with too little Gmail traffic are simply absent."""
    days: dict[str, dict] = {}
    errors = []
    for key, (std, _, _) in METRICS.items():
        body = {"metricDefinitions": [{"name": key, "baseMetric": {"standardMetric": std}}],
                "timeQuery": {"dateRanges": {"dateRanges": [{"start": _d(start), "end": _d(end)}]}},
                "aggregationGranularity": "DAILY", "pageSize": 200}
        try:
            for _ in range(5):
                d = _call("POST", f"domains/{domain}/domainStats:query", body)
                for st in d.get("domainStats", []):
                    dt = st.get("date") or {}
                    if dt.get("year"):
                        k = f"{dt['year']:04d}-{dt['month']:02d}-{dt['day']:02d}"
                        days.setdefault(k, {})[st.get("metric") or key] = _val(st.get("value") or {})
                if not d.get("nextPageToken"):
                    break
                body["pageToken"] = d["nextPageToken"]
        except PostmasterError as e:
            errors.append(f"{key}: {e}")
    return dict(sorted(days.items())), errors
