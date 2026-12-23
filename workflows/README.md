# ABM Denim workflows (SOPs)

One SOP per agent. Read the relevant one before running or changing an agent. Update it when you learn something (rate limits, payload quirks, failure modes).

Pipeline order: 01 sourcer > 02 pain > 03 scorer > 04 enricher > 05 personalizer > 06 approval > 07 sender/LinkedIn > 08 replies > 09 report/health.

| SOP | Agent | CLI name | Schedule (server tz) |
|---|---|---|---|
| 01_sourcer.md | agent_01_sourcer | sourcer | daily 02:00 |
| 02_pain.md | agent_02_pain | pain | hourly :10 |
| 03_scorer.md | agent_03_scorer | scorer | hourly :30 |
| 04_enricher.md | agent_04_enricher | enricher | hourly :45 |
| 05_personalizer.md | agent_05_personalizer | personalizer | hourly :50 |
| 06_approval.md | agent_06_approval + dashboard.py | approval (sheet mirror only) | every 10 min |
| 07_sender.md | agent_07_sender | launch, linkedin | launch Mon-Fri 9-15h :05; linkedin Mon-Fri 08:00 |
| 08_replies.md | agent_08_replies + webhooks | replies | every 5 min + webhooks |
| 09_report.md | agent_09_report | report, health | report Mon 08:30; health every 6h |

Run one agent: `python main.py --run <cli name>`. Setup: see `../SETUP.md`.

Hard rules that apply to every SOP:
- Nothing unverified is sent. The send gate is `db.is_sendable()`.
- Messaging rules live in `guardrails.py` (no price/tariff/guarantee/pressure, region-only credential, scarcity off until owner sign-off).
- Secrets only in `.env` / Railway variables.
- Paid APIs (Apify, Apollo, verifiers, Claude): ask before re-running a large batch.

| 10_healer.md | agent_10_healer + selfheal.py | healer | every 30 min (:20, :50) |

Self-healing log, pause switches and escalation rules: see `10_healer.md` (dashboard > Self-healing).

Learned 2026-12-23: a bare `CronTrigger(...)` ignores the scheduler timezone and uses the server clock (UTC on Railway). `main.build_jobs` now passes `timezone=sched.timezone` to every trigger; before that fix every daily job ran 5 hours early on US time.
