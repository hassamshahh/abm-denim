"""Sending inboxes and domains: live Instantly data + DNS checks, cached briefly.

Used by the dashboard's Inboxes page and the healer's inbox check. Everything here is
read-only and free (Instantly stats endpoints, public DNS over HTTPS). Calls are cached
(Instantly 60 s, DNS 1 h) so page refreshes and the healer never hammer either service.
"""
import logging
import threading
import time
from datetime import date, datetime, timedelta

import httpx

from config import get_config
from integrations import instantly

logger = logging.getLogger(__name__)

# Codes per Instantly API v2. Unknown codes are shown raw; anything below 1 counts as a problem.
ACCOUNT_STATUS = {1: "active", 2: "paused", -1: "connection error", -2: "soft bounce error", -3: "sending error"}
WARMUP_STATUS = {1: "warming", 0: "warmup paused", -1: "warmup banned", -2: "spam folder unknown",
                 -3: "permanent suspension"}
CAMPAIGN_STATUS = {0: "draft", 1: "active", 2: "paused", 3: "completed", 4: "running subsequences",
                   -1: "accounts unhealthy", -2: "bounce protect", -99: "account suspended"}
PROVIDERS = {1: "custom IMAP", 2: "Google", 3: "Microsoft", 4: "AWS"}
DKIM_SELECTORS = {2: ["google"], 3: ["selector1", "selector2"]}

# The date-range options shared by every dashboard page.
RANGES = {"3d": (3, "3 days"), "7d": (7, "7 days"), "30d": (30, "Month"), "90d": (90, "Quarter"),
          "1y": (365, "Year")}
DEFAULT_RANGE = "7d"

HEALTH_WARN = 90            # warmup health score below this needs a look
API_TTL, DNS_TTL = 60, 3600
_cache: dict = {}
_lock = threading.Lock()


def range_key(r: str | None) -> str:
    return r if r in RANGES else DEFAULT_RANGE


def range_dates(r: str, today: date | None = None) -> tuple[date, date]:
    """Inclusive local dates: '3d' = today and the 2 days before."""
    days = RANGES[range_key(r)][0]
    today = today or local_today()
    return today - timedelta(days=days - 1), today


def local_today() -> date:
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo(get_config().timezone)).date()
    except Exception:
        return datetime.utcnow().date()


def _cached(key, ttl: int, fn, fresh: bool = False):
    now = time.time()
    with _lock:
        hit = _cache.get(key)
    if hit and not fresh and now - hit[0] < ttl:
        return hit[1], hit[0]
    val = fn()
    with _lock:
        _cache[key] = (now, val)
    return val, now


def clear_cache() -> None:
    with _lock:
        _cache.clear()


# ---------- DNS ----------
def _txt(name: str, rtype: str = "TXT") -> list[str]:
    r = httpx.get("https://cloudflare-dns.com/dns-query", params={"name": name, "type": rtype},
                  headers={"accept": "application/dns-json"}, timeout=8)
    r.raise_for_status()
    return [a.get("data", "").strip('"').replace('" "', "") for a in r.json().get("Answer", [])]


def check_dns(domain: str, provider: int | None = None) -> dict:
    """{mx, spf, dkim, dmarc: (ok: bool|None, note)}; None = lookup failed."""
    out = {}
    try:
        mx = _txt(domain, "MX")
        out["mx"] = (bool(mx), ", ".join(m.split()[-1].rstrip(".") for m in mx) or "no MX record")
    except Exception as e:
        out["mx"] = (None, f"lookup failed: {type(e).__name__}")
    try:
        spf = [t for t in _txt(domain) if t.lower().startswith("v=spf1")]
        out["spf"] = (len(spf) == 1, spf[0] if len(spf) == 1 else
                      ("no SPF record" if not spf else f"{len(spf)} SPF records (must be exactly one)"))
    except Exception as e:
        out["spf"] = (None, f"lookup failed: {type(e).__name__}")
    try:
        dm = [t for t in _txt(f"_dmarc.{domain}") if t.upper().startswith("V=DMARC1")]
        policy = next((p.split("=", 1)[1].strip() for p in (dm[0].split(";") if dm else [])
                       if p.strip().startswith("p=")), "")
        out["dmarc"] = (bool(dm), f"policy {policy}" if dm else "no DMARC record")
    except Exception as e:
        out["dmarc"] = (None, f"lookup failed: {type(e).__name__}")
    found, err = None, None
    for sel in DKIM_SELECTORS.get(provider or 0, ["google", "selector1", "default"]):
        try:
            if any("p=" in t for t in _txt(f"{sel}._domainkey.{domain}")):
                found = sel
                break
        except Exception as e:
            err = e
    out["dkim"] = ((True, f"selector {found}") if found else
                   (None, f"lookup failed: {type(err).__name__}") if err else (False, "no DKIM key found"))
    return out


def dns_for(domain: str, provider: int | None = None, fresh: bool = False) -> dict:
    return _cached(("dns", domain), DNS_TTL, lambda: check_dns(domain, provider), fresh)[0]


# ---------- Instantly ----------
def _day_rows(per_day: dict, start: date, end: date) -> dict:
    tot = {"sent": 0, "received": 0, "landed_inbox": 0, "landed_spam": 0}
    for d, v in (per_day or {}).items():
        try:
            dd = date.fromisoformat(d[:10])
        except ValueError:
            continue
        if start <= dd <= end:
            for k in tot:
                tot[k] += int(v.get(k) or 0)
    return tot


def snapshot(r: str = DEFAULT_RANGE, fresh: bool = False) -> dict:
    """Everything the Inboxes page needs. Raises only if Instantly itself is unreachable."""
    cfg = get_config()
    start, end = range_dates(r)
    accounts, fetched = _cached("accounts", API_TTL, instantly.list_accounts, fresh)
    emails = sorted(a["email"] for a in accounts)
    warm, _ = _cached(("warmup", tuple(emails)), API_TTL, lambda: instantly.warmup_analytics(emails), fresh)
    per_email = warm.get("email_date_data", {}) or {}
    agg = warm.get("aggregate_data", {}) or {}

    inboxes, daily = [], {}
    for a in sorted(accounts, key=lambda x: x["email"]):
        e = a["email"]
        for d, v in (per_email.get(e) or {}).items():
            t = daily.setdefault(d[:10], {"sent": 0, "landed_inbox": 0, "landed_spam": 0, "received": 0})
            for k in t:
                t[k] += int(v.get(k) or 0)
        inboxes.append({
            "email": e, "domain": e.split("@")[-1].lower(),
            "status": a.get("status"), "warmup_status": a.get("warmup_status"),
            "score": a.get("stat_warmup_score"),
            "health": (agg.get(e) or {}).get("health_score", a.get("stat_warmup_score")),
            "daily_limit": a.get("daily_limit"), "setup_pending": a.get("setup_pending"),
            "provider": a.get("provider_code"),
            "warmup_limit": (a.get("warmup") or {}).get("limit"),
            "warmup_start": a.get("timestamp_warmup_start"),
            "range": _day_rows(per_email.get(e), start, end),
        })
    zero = {"sent": 0, "landed_inbox": 0, "landed_spam": 0, "received": 0}
    days = [(str(start + timedelta(days=i)), daily.get(str(start + timedelta(days=i)), dict(zero)))
            for i in range((end - start).days + 1)]        # every day in the range, gaps as zero

    camp, totals, cdaily, camp_err = None, {}, [], None
    if cfg.instantly_campaign_id:
        try:
            camp, _ = _cached("campaign", API_TTL, instantly.get_campaign, fresh)
            totals, _ = _cached(("overview", r, str(end)), API_TTL,
                                lambda: instantly.campaign_overview(str(start), str(end)), fresh)
            cdaily, _ = _cached(("cdaily", r, str(end)), API_TTL,
                                lambda: instantly.campaign_daily(str(start), str(end)), fresh)
        except Exception as e:
            camp_err = str(e)[:200]

    domains: dict[str, list] = {}
    for i in inboxes:
        domains.setdefault(i["domain"], []).append(i)
    return {"range": range_key(r), "start": start, "end": end, "fetched": fetched,
            "inboxes": inboxes, "domains": domains, "warmup_days": days,
            "campaign": camp, "totals": totals or {}, "campaign_daily": cdaily, "campaign_error": camp_err}


def problems(inboxes: list[dict]) -> list[tuple[str, str]]:
    """(email, what is wrong) for each inbox that needs a human."""
    out = []
    for i in inboxes:
        why = []
        if i["status"] != 1:
            why.append(f"status {ACCOUNT_STATUS.get(i['status'], i['status'])}")
        if i["warmup_status"] != 1:
            why.append(WARMUP_STATUS.get(i["warmup_status"], f"warmup status {i['warmup_status']}"))
        if i["setup_pending"]:
            why.append("setup pending in Instantly")
        if isinstance(i["health"], (int, float)) and i["health"] < HEALTH_WARN:
            why.append(f"warmup health {i['health']}% (under {HEALTH_WARN}%)")
        if why:
            out.append((i["email"], "; ".join(why)))
    return out


def dns_problems(domain: str, provider: int | None) -> list[str]:
    """Only definite failures; a failed lookup is not reported as a broken record."""
    return [f"{k.upper()}: {note}" for k, (ok, note) in dns_for(domain, provider).items() if ok is False]


# ---------- Google Postmaster Tools ----------
PM_TTL = 6 * 3600          # Gmail publishes once a day; no need to ask more often


def postmaster(r: str = DEFAULT_RANGE, domains: list[str] | None = None, fresh: bool = False) -> dict:
    """{configured, error, domains: {domain: {listed, verified, compliance, days, latest, errors}}}."""
    from integrations import postmaster as pm
    if not pm.configured():
        return {"configured": False}
    start, end = range_dates(r)
    try:
        listed, _ = _cached(("pm_domains",), PM_TTL, pm.list_domains, fresh)
    except Exception as e:
        return {"configured": True, "error": str(e)[:200], "domains": {}}
    by = {d["domain"]: d for d in listed}
    out = {}
    for dom in sorted(set(domains or []) | set(by)):
        info = by.get(dom)
        row = {"listed": bool(info), "verified": bool(info and info["verified"]),
               "compliance": None, "days": {}, "errors": []}
        if row["verified"]:
            try:
                row["compliance"], _ = _cached(("pm_comp", dom), PM_TTL, lambda d=dom: pm.compliance(d), fresh)
            except Exception as e:
                row["errors"].append(f"compliance: {str(e)[:150]}")
            try:
                (days, errs), _ = _cached(("pm_stats", dom, r, str(end)), PM_TTL,
                                          lambda d=dom: pm.stats(d, start, end), fresh)
                row["days"], row["errors"] = days, row["errors"] + errs
            except Exception as e:
                row["errors"].append(f"stats: {str(e)[:150]}")
        latest = {}
        for _, vals in sorted(row["days"].items()):
            latest.update({k: v for k, v in vals.items() if v is not None})
        row["latest"] = latest
        out[dom] = row
    return {"configured": True, "error": None, "domains": out}
