"""Agent 02: Pain Detector.

For each `new` account: crawl the site (Apify), optionally pull reviews/jobs (Apify, if
actors are configured), then ask Claude to extract structured facts + "burned" signals.
Output is strict JSON; anything malformed leaves the account `new` for retry.

Self-healing (audit 2026-12-22): oldest accounts first; each failure bumps
`pain_attempts` and after PAIN_MAX_ATTEMPTS the account is rejected (analysis_failed),
so a broken site cannot cost a crawl + a Claude call every hour forever. At most
PAIN_DAILY_CAP accounts are analysed per UTC day (spend ceiling).
"""
import json
import logging
from datetime import datetime

from anthropic import Anthropic

from agents.common import text_of, tracked
from config import get_config
from db import Account, get_session, kv_get, kv_set
from integrations import apify_client as apify
from selfheal import record

logger = logging.getLogger(__name__)

PROMPT = """You analyse a US apparel brand's website text for a men's-jeans manufacturer.
Return ONLY JSON with these keys:
 is_brand (bool: a real brand selling its own label, not a marketplace/blog/factory/agent)
 mens_jeans_core (bool: men's jeans/denim are a core part of the assortment)
 womens_only (bool)
 us_made_vertical (bool: manufactures its own jeans in the US)
 luxury_selvedge_japan (bool: premium Japanese-selvedge niche)
 segment ("catalogue" | "volume" | "growing_dtc" | "other")
 est_scale ("tiny" | "small" | "mid" | "large": rough size of the business from the text)
 burned_signals: list of {"type": "review_shade"|"review_fit"|"review_quality"|"stockout"|"hiring_sourcing"|"supplier_trouble", "evidence": "short quote"}
Only include burned_signals that are explicitly evidenced in the text. Do not guess.

TEXT:
"""


def _extract_json(text: str) -> dict | None:
    try:
        start, end = text.index("{"), text.rindex("}") + 1
        return json.loads(text[start:end])
    except (ValueError, json.JSONDecodeError):
        return None


def analyse_text(text: str) -> dict | None:
    cfg = get_config()
    client = Anthropic(api_key=cfg.anthropic_api_key)
    msg = client.messages.create(model=cfg.claude_model, max_tokens=4000, output_config={"effort": "low"},
                                 messages=[{"role": "user", "content": PROMPT + text[:12000]}])
    return _extract_json(text_of(msg))


def _gather_text(acc: Account) -> str:
    cfg = get_config()
    parts = [apify.crawl_site(f"https://{acc.domain}")]
    if cfg.actor_reviews:
        items = apify.run_actor(cfg.actor_reviews, {"query": f"{acc.name or acc.domain} jeans reviews"}, 30)
        parts.append("REVIEWS:\n" + "\n".join(str(i.get("text") or i.get("review") or "") for i in items))
    if cfg.actor_jobs:
        items = apify.run_actor(cfg.actor_jobs, {"query": f"{acc.name or acc.domain} sourcing production"}, 10)
        parts.append("JOBS:\n" + "\n".join(str(i.get("title") or "") for i in items))
    return "\n\n".join(p for p in parts if p)


PAIN_MAX_ATTEMPTS = 3


def _fail(acc: Account, reason: str, stats: dict) -> None:
    acc.pain_attempts = (acc.pain_attempts or 0) + 1
    acc.last_error = reason[:300]
    stats["failed"] += 1
    if acc.pain_attempts >= PAIN_MAX_ATTEMPTS:
        acc.status, acc.disqualifiers = "rejected", [*(acc.disqualifiers or []), "analysis_failed"]
        stats["parked"] += 1
        record("account_parked", acc.domain, detail=f"{acc.pain_attempts} attempts. Last error: {reason}"[:600])


@tracked("02_pain", alert_on_zero=False)
def run(limit: int = 25, now: datetime | None = None) -> dict:
    stats = {"analysed": 0, "rejected_not_brand": 0, "failed": 0, "parked": 0}
    day_key = f"pain_done:{(now or datetime.utcnow()):%Y-%m-%d}"
    with get_session() as s:
        done_today = int(kv_get(s, day_key, "0") or 0)
        room = get_config().pain_daily_cap - done_today
        if room <= 0:
            backlog = s.query(Account).filter_by(status="new").count()
            stats["capped"] = done_today
            record("spend_cap", "02_pain", detail=f"{done_today} analysed today; {backlog} still waiting.")
            return stats
        ids = [a.id for a in s.query(Account).filter_by(status="new")
               .order_by(Account.created_at, Account.id).limit(min(limit, room))]

    for aid in ids:
        with get_session() as s:
            kv_set(s, day_key, str(done_today := done_today + 1))    # every attempt costs money
            acc = s.get(Account, aid)
            try:
                text = _gather_text(acc)
                if len(text) < 200:
                    acc.status, acc.disqualifiers = "rejected", [*acc.disqualifiers, "no_site_content"]
                    continue
                facts = analyse_text(text)
                if not facts:
                    _fail(acc, "Claude returned no parseable JSON", stats)
                    continue
            except Exception as e:
                logger.warning("Pain analysis failed for %s: %s", acc.domain, e)
                _fail(acc, f"{type(e).__name__}: {e}", stats)
                continue

            acc.site_summary = text[:1500]
            if not facts.get("is_brand"):
                acc.status, acc.disqualifiers = "rejected", [*acc.disqualifiers, "not_a_brand"]
                stats["rejected_not_brand"] += 1
                continue
            acc.mens_jeans_core = bool(facts.get("mens_jeans_core"))
            acc.segment = facts.get("segment") if facts.get("segment") != "other" else None
            acc.burned_signals = facts.get("burned_signals") or []
            dq = list(acc.disqualifiers or [])
            if facts.get("womens_only"):
                dq.append("womens_only")
            if facts.get("us_made_vertical"):
                dq.append("us_made_vertical")
            if facts.get("luxury_selvedge_japan"):
                dq.append("luxury_selvedge_japan")
            if facts.get("est_scale") == "tiny":
                dq.append("under_moq")
            acc.disqualifiers = dq
            acc.est_pcs_per_run = {"small": 1500, "mid": 4000, "large": 9000}.get(facts.get("est_scale"))
            acc.status = "analysed"
            stats["analysed"] += 1
    return stats
