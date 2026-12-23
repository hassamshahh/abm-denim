# ABM Denim: setup checklist (zero to first live send)

Work top to bottom. Phase 0 runs in parallel with everything else because inbox warm-up takes 2–3 weeks.
Nothing is sent until you set `EMAIL_AUTO_SEND=true` in Phase 7.

Variable names below match `.env.example`. Put real values in `.env` (local) or Railway Variables (prod). Never commit them.

---

## Phase 0: Start now (long lead time)

- [ ] Buy 3 lookalike sending domains (never cold-send from the main domain).
- [ ] On each domain, set up SPF, DKIM and DMARC and create 2 Google Workspace inboxes (6 total).
- [ ] Connect the 6 inboxes to Instantly and start warm-up. Wait about 2–3 weeks before launch.
- [ ] Create the Cal.com booking page for the sales call. Copy its public URL (this becomes `CALCOM_BOOKING_LINK`).
- [ ] Decide the CAN-SPAM identity:
  - the name that signs the emails (`SENDER_NAME`)
  - a real postal address (`SENDER_POSTAL_ADDRESS`)

## Phase 1: Accounts and API keys

| Service | What you need | Env var |
|---|---|---|
| Anthropic | API key | `ANTHROPIC_API_KEY` |
| Apify | Starter plan, API token | `APIFY_API_TOKEN` |
| Apollo | Basic plan, API key (people only) | `APOLLO_API_KEY` |
| MillionVerifier | Pay-as-you-go key | `MILLIONVERIFIER_API_KEY` |
| Reoon | Pay-as-you-go key | `REOON_API_KEY` |
| Instantly | Growth plan, API key | `INSTANTLY_API_KEY` |

- [ ] Add a small credit balance to MillionVerifier and Reoon. With no keys, verification fails closed and nothing is sendable.
- [ ] Optional: make a Slack, Discord or Telegram incoming-webhook URL for alerts (`ALERT_WEBHOOK_URL`). Without it, failures are only logged.

## Phase 2: Dashboard login (replaces the Google Sheet)

- [ ] Choose a long random password (16+ characters) and set it as `DASHBOARD_PASSWORD` in Railway. Without it, the dashboard stays locked (HTTP 503).
- [ ] After deploy, open `https://<your-domain>/` and log in. Approvals, replies, the LinkedIn queue, the pipeline, the report and health are all there.
- [ ] No Google account, service account or Sheet is needed. Optional: set `ABM_SHEET_ID` and `GOOGLE_SERVICE_ACCOUNT_B64` only if you also want a Sheets mirror.

## Phase 3: Apify actors

- [ ] `APIFY_ACTOR_GOOGLE_SERP` and `APIFY_ACTOR_WEBSITE` are already set to the Apify defaults. These are enough to start.
- [ ] Optional, choose from the Apify Store later. An empty value means that source is skipped:
  - `APIFY_ACTOR_AMAZON`
  - `APIFY_ACTOR_IMPORTS` (ImportYeti or similar)
  - `APIFY_ACTOR_REVIEWS`
  - `APIFY_ACTOR_JOBS`
- [ ] Each of these actors has its own output format. After picking one, run it once and check that the sourcer parses its output before relying on it.

## Phase 4: Instantly campaign

- [ ] Create one campaign with 4 email steps. Use these delays: step 1 at day 0, step 2 at +3, step 3 at +5, step 4 at +7 (that is D1, D4, D9, D16).
- [ ] Make each step's content use only the per-lead variables:
  - step 1: subject `{{subject_1}}`, body `{{body_1}}`
  - steps 2–4: bodies `{{body_2}}`, `{{body_3}}`, `{{body_4}}`
  - in every step, end the body with `{{footer}}`
- [ ] Attach the 6 warmed inboxes. Set the sending window to weekdays during US business hours.
- [ ] Copy the campaign ID into `INSTANTLY_CAMPAIGN_ID`.
- [ ] Leave the campaign **paused** until Phase 7.

## Phase 5: Deploy to Railway

> **Deployed 2026-12-22.** Project `abm-denim` (services `web` + `Postgres`), URL https://web-production-5d13642a.up.railway.app. Lessons: Railway now builds with Railpack, which ignores `railway.json`'s startCommand, so the start command is in `Procfile` and the `RAILPACK_START_CMD` variable. `DATABASE_URL` is `${{Postgres.DATABASE_URL}}`; `config._normalize_db` forces the `postgresql+psycopg2://` driver (SQLAlchemy 2.1 would pick psycopg 3, which is not installed). Requirements are pinned to the tested versions. Redeploy: `railway up --service web --ci` from `abm-denim/` (CLI at `D:\Claude\Lead system\.tmp\railway\railway.exe`).

- [ ] Create a Railway project from the `abm-denim` folder (GitHub repo or `railway up`).
- [ ] Add the Postgres plugin. Railway sets `DATABASE_URL` for you.
- [ ] Add all variables from Phases 0–4, plus the required ones below:
  - `SENDER_NAME`, `SENDER_POSTAL_ADDRESS`, `CALCOM_BOOKING_LINK`
  - `EMAIL_AUTO_SEND=false` (keep it off for now)
  - `TIMEZONE=America/New_York`
- [ ] Keep it at **one replica**. The scheduler lives inside the web process, and two replicas would run every job twice. The service is set to 1 replica in Railway's settings (checked 2026-12-23). `railway.json` was removed that day: Railway confirmed no service read it (Config as Code deprecated 2027-01-01), and the replacement (`.railway/railway.ts`) needs a Node package that could make Railpack build this Python app as Node, so the Procfile + `RAILPACK_START_CMD` setup stays.
- [ ] Generate a public domain for the service.
- [ ] Create the tables once: run `python main.py --init-db` from a Railway shell or one-off command.
- [ ] Confirm `https://<your-domain>/health` returns 200.
  - Every agent shows as stale until its first run. That is normal.

## Phase 6: Webhooks (generate each secret yourself, e.g. 32+ random characters)

Both endpoints return 401 until their secret is set.

**Instantly**
- [x] Set `INSTANTLY_WEBHOOK_SECRET` in Railway.
- [x] In Instantly, add a webhook to `https://<your-domain>/webhooks/instantly` for reply, bounce and unsubscribe events.
- [x] Add the custom header `X-Webhook-Secret: <the secret>`. If Instantly can't send headers, use the URL form `...?token=<the secret>` instead.

Done 2026-12-22 through the API (`POST /api/v2/webhooks`): three webhooks scoped to the ABM campaign, for `reply_received`, `email_bounced` and `lead_unsubscribed`. Instantly accepts a `headers` object. A test post with the secret returned 200 `ignored`; a wrong secret returned 401.

**Cal.com** (skipped for now: no booking link yet. Reply drafts simply leave out the "pick a time" line.)
- [ ] Set `CALCOM_WEBHOOK_SECRET` in Railway.
- [ ] In Cal.com, add a webhook to `https://<your-domain>/webhooks/calcom`. Subscribe to BOOKING_CREATED, BOOKING_CANCELLED and BOOKING_RESCHEDULED, and enter the same secret.

**Confirm both parse real events** (the field names are based on the providers' docs and are unverified):
- [ ] Make a test booking in Cal.com. Check that a row appears in the `bookings` table and that you get an alert.
- [ ] Send a reply to a test lead in Instantly. Check that it appears on the dashboard's Replies page.
- [ ] If either one is rejected or mis-parsed, send me the payload from the Railway logs and I'll fix the parser.

## Phase 7: Dry run, then go live

**Dry run on about 10 accounts (low cost, nothing is sent):**
- [ ] Run each agent once, in this order. Run on Railway, or locally with `python main.py --run <name>`:
  1. `sourcer`
  2. `pain`
  3. `scorer`
  4. `enricher`
  5. `personalizer`
- [ ] Review the output:
  - Spot-check 20 sourced accounts. They should be real US brands selling men's jeans.
  - Check the top-scored accounts' scores and burned signals.
  - Confirm every enriched contact has `verify_status` and `verified_at` set.
  - Open the dashboard's Approvals page and read the drafted sequences.
- [ ] Test the guardrails: edit a draft on the Approvals page to add a price, "guaranteed" or a duty claim, then click Approve. It must come back as "blocked".
- [ ] Test the verification gate with 5 known-bad or catch-all addresses. None may become sendable.
- [ ] Approve 3–5 good sequences with the Approve button.
- [ ] Run `launch` with `EMAIL_AUTO_SEND=false`. It logs what it would send, and sends nothing.

**Deliverability check before real sending:**
- [ ] Send a test from each inbox to mail-tester.com. Each must score 9/10 or higher.
- [ ] Warm-up has run 2–3 weeks and inbox health in Instantly is green.

**Go live (soft launch):**
- [ ] Set `EMAIL_AUTO_SEND=true` in Railway and activate the Instantly campaign.
- [ ] Start with `DAILY_LAUNCH_CAP=15` and keep it for the first 2 weeks.
- [ ] Due LinkedIn tasks appear on the dashboard's LinkedIn page. Send them by hand and click Done.

## Phase 8: Ongoing checks

- [ ] Daily, first week: glance at the Overview and Health pages and the bounce rate. If bounces go above 2%, stop launches and investigate.
- [ ] Monday: read the Report page.
- [ ] Soft-launch targets (after 2 weeks): reply rate above 3%, positive reply above 1%.
- [ ] Shut your laptop for 48 hours once. Confirm every agent on the Health page stayed fresh and a test reply was still captured.
- [ ] After 4–6 weeks at 1% booked-call rate or better, upgrade the import-data source first.

## Left off on purpose

- Scarcity and founding-brand angles stay off (`SCARCITY_ENABLED=false`) until the owner confirms PDF §11.
- Reply drafts are never auto-sent. You review and send them from Instantly.
- The `workflows/` SOPs are not written yet (project rules say to ask first).


## Self-healing (added 2026-12-23)
The healer (agent 10, every 30 min) fixes what is safe to fix, logs everything on the dashboard's **Self-healing** page and escalates the rest. See `workflows/10_healer.md`.
- [ ] Set `ALERT_WEBHOOK_URL` (Slack incoming webhook, Discord webhook, or any URL that accepts JSON `{"text": ...}`). Until it is set, escalations only reach the logs and the dashboard.
- Optional tuning: `PAIN_DAILY_CAP` (default 60 site analyses/day), `BOUNCE_PAUSE_RATE` (default 0.03), `BOUNCE_MIN_SAMPLE` (default 20 launches).
- The bounce brake and circuit breaker pause things on their own; only you resume them (Self-healing page). The page also has an emergency "Pause launches" button.

## Backups, dashboard address and phone use (added 2026-12-23)
- **Nightly backup:** job `backup` (03:30 local) writes a gzip JSON snapshot of every table to `/data/backups` (Railway volume `web-volume`, mounted on the web service) and keeps the last `BACKUP_KEEP` (default 14). The healer re-runs it if it is over 30 hours old and flags a missing volume.
- **Download a copy:** dashboard, Health page, "Download a fresh backup" (or any nightly file). Keep one off Railway now and then (e.g. weekly to Google Drive).
- **Restore:** `python scripts/restore_backup.py --file abm-....json.gz --database-url <url>` into an empty database (`--force` to overwrite, asks you to type YES).
- [ ] Optional second layer: Railway's own Postgres backups (Postgres service, Backups tab), if your plan has them.
- **Dashboard address:** `https://app.abmdenim.com` (custom domain on the web service). DNS at Cloudflare: CNAME `app` to the target `railway domain status` shows, proxy OFF (grey cloud), plus the `_railway-verify.app` TXT record. The railway.app URL keeps working; webhooks can stay on it.
- **Phone:** open the address in Safari/Chrome and "Add to Home Screen". Bottom tabs: Home, Approve, Replies, LinkedIn, More.

## Inboxes page and date ranges (added 2026-12-23)
- **Inboxes** (`/dashboard/inboxes`, phone: More > Inboxes): every Instantly inbox grouped by sending domain, with status, warmup status, warmup health, daily limit, warmup sent/landed per inbox, MX/SPF/DKIM/DMARC checks per domain, the campaign's numbers and a per-day warmup chart. Live from Instantly (cached 60 s, page refreshes itself every minute while open; "Refresh" skips the cache). Needs only `INSTANTLY_API_KEY` + `INSTANTLY_CAMPAIGN_ID`.
- **Date ranges** on Overview, Inboxes and Report: 3 days, 7 days, Month (30), Quarter (90), Year (365). Charts past 60 days group by week.
- The healer checks inboxes every 30 minutes: an inbox that is disconnected, has warmup off or health under 90% opens an `inbox_problem`; a missing SPF/DKIM/DMARC/MX opens `domain_dns`. Both alert you and close themselves when fixed. If no inbox can send while EMAIL_AUTO_SEND=true, launches pause.

## Leads view and Google Postmaster Tools (added 2026-12-23)
- **Leads** (was Pipeline): Companies or People view; filter by status, industry, state, source, minimum score, or search brand/domain/industry/person/email; sort by score, name, staff, added, industry, state; Breakdown chips give the bird's-eye counts (click to narrow); Export CSV downloads exactly the filtered set. Each brand opens a detail page: Apollo company profile (industry, description, location, staff, revenue, founded, phone, keywords), every link (website, LinkedIn, X, Facebook, Crunchbase, Apollo, plus Instagram/Amazon/import-records/reviews/news searches), each person with title, seniority, location, email + verification, LinkedIn and Apollo links, a timeline, and the raw Apollo data.
- Apollo profile data is stored from calls already paid for (company search rows and each people/match), so it adds no credits. It fills in as enrichment runs after the Apollo upgrade. Phone numbers and personal emails are never requested (extra credits).
- [ ] **Postmaster Tools** (Inboxes page, "Gmail reputation"): 1) postmaster.google.com, signed in as the Workspace account: add getabmdenim.com and abmdenimusa.com, add each TXT record in Cloudflare, Verify. 2) Google Cloud (same account): new project, enable "Gmail Postmaster Tools API", OAuth consent screen **Internal** (Internal tokens do not expire after 7 days), OAuth client type **Desktop app**. 3) `.env`: POSTMASTER_CLIENT_ID, POSTMASTER_CLIENT_SECRET; run `python scripts/postmaster_auth.py` and sign in; copy the three POSTMASTER_* values to Railway. Gmail only reports days with enough Gmail-bound mail, so expect gaps at low volume.
