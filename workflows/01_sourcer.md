# 01 Signal Sourcer

**Objective:** find US brands that sell men's jeans and create Account rows (deduped by domain).
**Code:** `agents/agent_01_sourcer.py`, `integrations/apify_client.py`. **Run:** `python main.py --run sourcer`.
**Inputs:** `APIFY_API_TOKEN`; `ICP["google_queries"]` in `config.py`; optional `APIFY_ACTOR_AMAZON`, `APIFY_ACTOR_IMPORTS`.
**Steps:** run Google SERP queries via Apify; optionally Amazon and import-data actors; drop `DOMAIN_BLOCKLIST` hosts (marketplaces, social); upsert Account by registrable domain with `source`.
**Output:** new Account rows, state "new".
**Edge cases:**
- Empty actor ID means that source is skipped, not an error.
- Zero new accounts triggers an alert (`alert_on_zero`); check query list and Apify credit.
- Amazon/import actors have different output shapes. Run once and inspect before trusting.
**Cost:** Apify usage per run. Ask before widening the query list.

## Learned in the first live dry run (2026-12-16)
- apify-client 3.x returns a `Run` model, not a dict; `run_actor` now handles both and caps cost per run with `APIFY_MAX_RUN_USD` (default 2).
- A search can return the same domain twice in one batch; `_upsert` now flushes per insert.
- Yield was poor: 2 generic queries gave 9 domains, none qualified (big retailers, listicle blogs, a sourcing agent, a Brazilian denim supplier, a closed Shopify store). Generic "men's jeans brand" queries attract retailers and competitors. Use narrower DTC-style queries and add retailers/marketplaces to `DOMAIN_BLOCKLIST` as they appear.
**Learned 2026-12-22:** Google SERP is a low-yield channel for this market (best run: about 2 real brands in 13 domains; the rest retailers, resale sites, listicles). Apollo company search is now the main source (`integrations/apollo_companies.py`, filters in `config.ICP["apollo_companies"]`): keyword tags (men's jeans, denim, jeans, western, workwear) x US HQ x 5-500 staff, excluding textile mills, agencies, trade shows and publishers by NAICS, plus name words (textile, mill, show, pvt, ltd) and non-US country. One page per run (1 Apollo credit), cursor kept in the `kv` table. Women's-only, US-made and luxury are left for Agent 02 to judge. Needs a paid Apollo plan; on the Free plan it logs `apollo_error` and Google still runs.

## Self-healing (2026-12-23)
- Each source runs on its own: a failing source is logged (`source_failed`) and skipped; the run fails only if every enabled source failed.
- A source can be paused (`pause:source:<name>`); the healer pauses Google if it never yields a qualified brand while Apollo does.
- Apollo cursor moves to the next query only when the query's pages are used up (a page that was all noise no longer skips the rest).

**Apollo company rows (2026-12-23):** each search row carries the full organization dict (`org`); `_upsert` passes it to `leadinfo.apply_org`, so industry/location/links are saved at no extra cost.
