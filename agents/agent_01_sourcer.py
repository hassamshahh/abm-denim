"""Agent 01: Signal Sourcer.

Finds US brands that sell men's jeans. Sources (each optional, driven by env):
  google   Apify Google SERP over ICP queries
  amazon   Apify Amazon actor (brand names -> need domain resolution, see note)
  imports  Apify customs-data actor (consignee names + origin countries)
  apollo   Apollo company search (paid plan): keyword tags x US HQ x 5-500 staff, rotating
           through ICP["apollo_companies"]["keyword_queries"] one page per run
Dedupes by registrable domain; never overwrites existing accounts, only merges signals.

Each source runs independently (audit 2026-12-22): one failing source is logged and skipped,
the others still run; the run only fails if every enabled source failed. A source can be
paused (`pause:source:<name>`, e.g. by the healer when it never yields a qualified brand).

Note: actor output schemas differ per actor. `_parse_amazon` / `_parse_imports` map the
common field names and are the ONE place to adjust once the actors are chosen.
"""
import logging
from urllib.parse import urlparse

import tldextract

from agents.common import tracked
from config import DOMAIN_BLOCKLIST, ICP, get_config
from db import Account, get_session, kv_get, kv_set
from integrations import apify_client as apify
import leadinfo
from integrations import apollo_companies
from selfheal import paused, record, resolve

logger = logging.getLogger(__name__)
_extract = tldextract.TLDExtract(suffix_list_urls=())   # offline: bundled suffix list


def domain_of(url: str | None) -> str | None:
    if not url:
        return None
    host = urlparse(url if "//" in url else f"//{url}").netloc or url
    ext = _extract(host)
    if not ext.domain or not ext.suffix:
        return None
    d = f"{ext.domain}.{ext.suffix}".lower()
    return None if d in DOMAIN_BLOCKLIST else d


def _parse_google(items: list[dict]) -> list[dict]:
    return [{"domain": domain_of(i["url"]), "name": (i.get("title") or "").split("|")[0].strip()[:120],
             "source": "google"} for i in items if i.get("url")]


def _parse_amazon(items: list[dict]) -> list[dict]:
    out = []
    for i in items:
        brand = (i.get("brand") or "").strip()
        site = i.get("brandUrl") or i.get("sellerUrl") or i.get("website")
        if brand and site and domain_of(site):
            out.append({"domain": domain_of(site), "name": brand, "source": "amazon"})
    return out


def _parse_imports(items: list[dict]) -> list[dict]:
    out = []
    for i in items:
        site = i.get("website") or i.get("consigneeWebsite")
        d = domain_of(site)
        if d:
            out.append({"domain": d, "name": i.get("consignee") or i.get("name"), "source": "imports",
                        "imports": True, "origins": i.get("origins") or i.get("countries") or []})
    return out


def _upsert(rows: list[dict]) -> int:
    added = 0
    with get_session() as s:
        for r in rows:
            d = r.get("domain")
            if not d:
                continue
            acc = s.query(Account).filter_by(domain=d).first()
            if acc is None:
                acc = Account(domain=d, name=r.get("name"), source=r["source"],
                              sources_seen=[r["source"]], import_origins=[], burned_signals=[],
                              disqualifiers=[])
                s.add(acc)
                s.flush()          # autoflush is off: flush so a repeat of this domain in the same batch finds it
                added += 1
            elif r["source"] not in (acc.sources_seen or []):
                acc.sources_seen = [*acc.sources_seen, r["source"]]
            if r.get("revenue") and not acc.est_revenue_usd:
                acc.est_revenue_usd = r["revenue"]
            if r.get("employees") and not acc.employees:
                acc.employees = r["employees"]
            if r.get("org"):
                leadinfo.apply_org(acc, r["org"])        # industry, links, location: free with the search
            if r.get("imports"):
                acc.imports_denim_offshore = True
                acc.import_origins = sorted(set([*(acc.import_origins or []), *r.get("origins", [])]))
        s.flush()
    return added


def _apollo_rows(stats: dict) -> list[dict]:
    """One page per run, cycling query by query; the cursor survives restarts (kv table)."""
    f = ICP["apollo_companies"]
    queries = f["keyword_queries"]
    rows: list[dict] = []
    with get_session() as s:
        qi = int(kv_get(s, "apollo_src_query", "0")) % len(queries)
        page = int(kv_get(s, "apollo_src_page", "1"))
    for _ in range(f["pages_per_run"]):
        got, total = apollo_companies.search(queries[qi], page)    # ApolloError -> _source()
        rows += got
        page += 1
        # Move on only when the query is exhausted. (A page whose rows were all filtered out
        # as noise is NOT the end: the old `or not got` skipped the remaining pages.)
        if page > total:
            qi, page = (qi + 1) % len(queries), 1
    with get_session() as s:
        kv_set(s, "apollo_src_query", str(qi))
        kv_set(s, "apollo_src_page", str(page))
    return rows


def _source(name: str, fetch, stats: dict, failed: list[str]) -> int:
    """Run one source in isolation. Returns new accounts added."""
    if (why := paused(f"source:{name}")):
        stats[name] = "paused"
        logger.info("Source %s paused: %s", name, why)
        return 0
    try:
        rows = fetch()
    except Exception as e:
        failed.append(name)
        stats[name] = f"failed: {str(e)[:100]}"
        logger.warning("Source %s failed: %s", name, e)
        msg = str(e)
        if name == "apollo" and (" 401" in msg or " 403" in msg):
            record("apollo_plan", "Apollo company search", detail=msg[:300])
        else:
            record("source_failed", name, detail=f"{type(e).__name__}: {msg}"[:600])
        return 0
    stats[name] = len(rows)
    resolve("source_failed", name, "auto: source worked again")
    return _upsert(rows)


@tracked("01_sourcer", alert_on_zero=False)
def run() -> dict:
    cfg = get_config()
    stats: dict = {"new_accounts": 0}
    failed: list[str] = []
    sources = []
    if cfg.actor_google_serp:
        sources.append(("google", lambda: _parse_google(apify.google_search(ICP["google_queries"]))))
    if cfg.apollo_api_key:
        sources.append(("apollo", lambda: [r for r in _apollo_rows(stats) if domain_of(r["domain"])]))
    if cfg.actor_amazon:
        sources.append(("amazon", lambda: _parse_amazon(
            apify.run_actor(cfg.actor_amazon, {"search": "men's jeans", "country": "US"}))))
    if cfg.actor_imports:
        sources.append(("imports", lambda: _parse_imports(
            apify.run_actor(cfg.actor_imports, {"hsCode": "620342", "country": "US"}))))

    for name, fetch in sources:
        stats["new_accounts"] += _source(name, fetch, stats, failed)

    active = [n for n, _ in sources if stats.get(n) != "paused"]
    if active and len(failed) == len(active):
        raise RuntimeError(f"Every sourcing source failed: {', '.join(failed)}")
    logger.info("Sourcer: %s", stats)
    return stats
