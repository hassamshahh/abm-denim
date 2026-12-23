# 02 Pain Detector

**Objective:** crawl each new account's site and extract structured signals.
**Code:** `agents/agent_02_pain.py`. **Run:** `python main.py --run pain`.
**Inputs:** accounts awaiting analysis; `ANTHROPIC_API_KEY`; website actor.
**Steps:** crawl the site with Apify; Claude returns JSON: `is_brand`, `mens_jeans_core`, disqualifiers (women-only, tiny drop, US-made/vertical, Japan-selvedge luxury), `burned_signals` (shade/fit drift, stockouts, hiring, supplier switch).
**Output:** signals saved on the Account.
**Edge cases:** crawl failure or non-JSON model output leaves the account for retry; never invent signals. Reviews, jobs and imports signals need their actor IDs set.

## Learned in the first live dry run (2026-12-16)
- Claude can return a thinking block before the text block. Always read responses through `agents.common.text_of`, never `content[0].text`.
- Brand check worked: retailers, blogs, sourcing agents and competitors were rejected; sites with no crawlable content get `no_site_content`.

## Self-healing (2026-12-23)
- Oldest accounts first. Each failure bumps `pain_attempts`; after 3 the account is rejected with `analysis_failed` (was: retried every hour forever).
- Spend ceiling: at most `PAIN_DAILY_CAP` (default 60) analyses per UTC day.
