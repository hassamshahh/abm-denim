# 10 Healer (self-healing)

**Objective:** the system watches itself, fixes what is safe to fix, keeps a log for future reference, and escalates what needs a person.
**Code:** `agents/agent_10_healer.py` (checks), `selfheal.py` (incident log, escalation, pause switches), `agents/common.py` (`tracked`: pauses, circuit breaker). **Run:** `python main.py --run healer`. **Schedule:** every 30 min (:20, :50).
**Where to look:** dashboard > Self-healing (paused switches with Resume, problems that need you, full log). Weekly report alert includes a one-line digest.

## How a problem flows
1. An agent or a healer check calls `selfheal.record(kind, subject, detail, action)`.
2. Same kind + subject within 7 days bumps the existing row's count; otherwise a new row.
3. `PLAYBOOK[kind]` decides: `auto_fixed` (logged only) or `open` (needs a human), and when to alert: critical / needs-human at once, otherwise after `escalate_after` repeats. The same problem alerts at most once per 12h (`apollo_plan`: once a week).
4. A human resolves it on the dashboard and writes what fixed it. The next alert of the same kind quotes that note ("Last time this was fixed by ...").
5. Many incidents close themselves when the condition clears (agent succeeds again, events arrive, settings set).

## What fixes itself
| Problem | Automatic action |
|---|---|
| Site crawl / analysis fails | retried; after 3 tries the account is rejected (`analysis_failed`) |
| More than `PAIN_DAILY_CAP` (60) analyses today | stops until tomorrow |
| Apollo reveal fails mid-account | person not saved, account stays queued; parked after 3 tries |
| Apollo out of credits / plan blocks API | run stops, everything stays queued, alert |
| Verifier outage / no credits | email stays unverified (never sent) and is retried each run; parked after 10 |
| Claude returns no usable sequence 3 runs in a row | moved to Approvals > Write by hand |
| One sourcing source fails | skipped, other sources still run |
| Google yields 0 qualified from 40+ while another source qualifies | Google source paused |
| Free agent (scorer, approval, replies) stale | re-run immediately |
| Daily sourcing missed (restart at 2 am) | caught up once per 20h |
| Paid agent fails 5 times in a row | agent paused (circuit breaker) |
| 7-day bounce rate > `BOUNCE_PAUSE_RATE` (3%, min 20 launched) or 5+ bounces in 24h | launches paused (bounce brake) |
| Anyone at a company replies / unsubscribes | colleagues' sequences are held; "not interested" suppresses the whole domain |

## What always escalates to you
Bounce brake, paused agents, Apollo out of credits, scoring that qualifies nothing (with the reasons), hot replies waiting 24h, unclassifiable replies, no Instantly events for 10 days while launching, missing settings.

## Hard limits (do not relax without the owner)
The healer never changes code, never loosens a guardrail or the score threshold, never sends an email, never resumes anything a pause switch stopped (only a human does, from the dashboard), and never spends beyond what the normal schedule would.

**Env:** `ALERT_WEBHOOK_URL` (Slack/Discord/any JSON webhook; without it escalations only reach the logs and the dashboard), `PAIN_DAILY_CAP`, `BOUNCE_PAUSE_RATE`, `BOUNCE_MIN_SAMPLE`.
**Adding a check:** write `check_<name>(now) -> str` in `agent_10_healer.py`, add it to `CHECKS`, add its kinds to `PLAYBOOK` with title / severity / needs_human / escalate_after / auto / you, and a test in `tests/test_zz_selfheal.py`.

**Inbox check (added 2026-12-23):** `check_inboxes` reads Instantly `/accounts` + `/accounts/warmup-analytics` and public DNS (Cloudflare DoH) via `inboxes.py`. Instantly codes: account status 1 active, 2 paused, -1/-2/-3 connection/soft-bounce/sending error; warmup_status 1 on, 0 paused, negative = banned/suspended. Warmup analytics returns every day since warmup start (no date filter), so ranges are cut locally. The developer.instantly.ai v2 doc pages returned 404 on 2026-12-23; field names were confirmed by calling the API.
