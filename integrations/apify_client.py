"""Thin Apify wrapper. All non-people scraping goes through here.

Actor IDs come from config (env). An empty actor ID means "source disabled":
callers get [] and a log line, never an exception.
"""
import logging
from decimal import Decimal

from apify_client import ApifyClient

from config import get_config

logger = logging.getLogger(__name__)


def run_actor(actor_id: str, run_input: dict, max_items: int = 200) -> list[dict]:
    cfg = get_config()
    if not actor_id:
        logger.info("Actor not configured: source skipped")
        return []
    if not cfg.apify_token:
        logger.warning("APIFY_API_TOKEN not set: skipping %s", actor_id)
        return []
    client = ApifyClient(cfg.apify_token)
    try:
        # max_total_charge_usd: hard cost ceiling per run (pay-per-result actors stop at the cap)
        run = client.actor(actor_id).call(run_input=run_input,
                                          max_total_charge_usd=Decimal(str(cfg.apify_max_run_usd)))
        if run is None:
            raise RuntimeError(f"Apify actor {actor_id} returned no run")
        # apify-client >= 3 returns a Run model (attributes); older versions return a dict
        status = getattr(run, "status", None) or (run.get("status") if isinstance(run, dict) else None)
        dataset_id = getattr(run, "default_dataset_id", None) or (
            run.get("defaultDatasetId") if isinstance(run, dict) else None)
        if not dataset_id:
            raise RuntimeError(f"Apify actor {actor_id} produced no dataset (status={status})")
        ds = client.dataset(dataset_id)
        return list(ds.iterate_items(limit=max_items))
    except Exception as e:
        logger.error("Apify actor %s failed: %s", actor_id, e)
        raise


def google_search(queries: list[str], results_per_query: int = 30) -> list[dict]:
    """apify/google-search-scraper. Returns organic results flattened."""
    cfg = get_config()
    items = run_actor(cfg.actor_google_serp, {
        "queries": "\n".join(queries),
        "resultsPerPage": results_per_query,
        "maxPagesPerQuery": 1,
        "countryCode": "us",
        "languageCode": "en",
    }, max_items=len(queries) + 5)
    out = []
    for page in items:
        for r in page.get("organicResults", []) or []:
            out.append({"url": r.get("url"), "title": r.get("title"),
                        "description": r.get("description")})
    return out


def crawl_site(url: str, max_pages: int = 3) -> str:
    """apify/website-content-crawler. Returns concatenated page text (capped)."""
    cfg = get_config()
    items = run_actor(cfg.actor_website, {
        "startUrls": [{"url": url}],
        "maxCrawlPages": max_pages,
        "maxCrawlDepth": 1,
        "crawlerType": "cheerio",
    }, max_items=max_pages)
    return "\n\n".join((i.get("text") or "") for i in items)[:12000]
