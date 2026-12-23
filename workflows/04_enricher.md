# 04 Contact Enricher and Verifier

**Objective:** for passing accounts, find decision-makers and produce verified emails.
**Code:** `agents/agent_04_enricher.py`, `integrations/apollo_people.py`, `integrations/verifier.py`.
**Steps:** Apollo people search by persona titles (founder, sourcing/production lead, catalogue buyer), up to `MAX_CONTACTS_PER_ACCOUNT` (3); reveal email; verify; re-verify anything older than `VERIFY_MAX_AGE_DAYS` (30).
**Verification:** MillionVerifier: ok = valid; invalid/disposable = invalid; catch_all/unknown/error go to Reoon. Reoon: safe = valid; invalid/disposable/spamtrap = invalid; else risky. Missing keys fail closed (unknown).
**Send gate:** `is_sendable()` needs a non-empty email, `verify_status == "valid"`, and `verified_at` within 30 days.
**Edge cases:** Apollo is people only. Risky/unknown contacts are dropped or kept for LinkedIn only. Credits are spent on reveal and verify, so ask before big batches.
**Learned 2026-12-22 (first live test, 5 brands):**
- Apollo's Free plan blocks both API calls this agent uses (`mixed_people/api_search` and `people/match` return 403 `API_INACCESSIBLE`). A paid Apollo plan is required before going live.
- MillionVerifier with 0 credits returns `result: error` ("Insufficient credits"), so every email falls through to Reoon. Keep MillionVerifier topped up, or the costlier Reoon check runs on every email.
- Reoon returned `catch_all` (deliverable, score 75) for 4 of 6 Apollo-"verified" emails at US brands; only `safe` passes, so catch-all domains are dropped. Expect a large share of brand domains to be catch-all.
**People filters (tuned 2026-12-22 on live results, `config.ICP["apollo_people"]`):** exact titles (`include_similar_titles: false`), seniority manager and up, and exclusions for assistants, visual merchandisers, stores/retail, sales, marketing, tech and women's-only titles. Ranked per company: best person per persona; sourcing/production first, founder first at brands of 25 staff or fewer. This found e.g. "Director of Production and Global Sourcing" instead of a generic COO, and dropped an entry-level merchandiser.
**Apollo failures:** `find_people` raises `ApolloError`; the account stays `qualified` and is retried next run (it used to be marked `enriched` with no contacts, losing it). A 401/403 stops the run.
**Catch-all (decided 2026-12-22):** Reoon `catch_all` is stored as `catch_all`. Sendable only if Apollo's `email_status` is `verified` (`db.is_catch_all_sendable`), and the sender caps these at `CATCHALL_MAX_SHARE` (0.2) of `DAILY_LAUNCH_CAP`.

## Self-healing (2026-12-23)
- A failed Apollo reveal no longer saves the person without an email: the account stays `qualified` and the person is retried; parked after 3 attempts.
- Apollo 402/credit errors stop the run and alert (`apollo_credits`); 401/403 is logged as `apollo_plan` (expected until the upgrade).
- Verifier outage: email stays unverified (`verified_at` empty, never sendable) and is retried each run, parked after 10. Re-verification only re-checks valid / catch-all emails not yet launched.

**Apollo profiles (2026-12-23):** `reveal_email` now returns `(email, status, person)`; the enricher stores the person profile (seniority, location, links, headline) and the person's `organization` block on the account (industry, description, location, phone, links, keywords) via `leadinfo.py`. Same single people/match call, no extra credits. Raw payloads live in `apollo_raw` (employment_history dropped). Never request phones/personal emails without asking (extra credits).
