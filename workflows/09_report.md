# 09 Weekly Report and Health

**Objective:** weekly funnel and tuning suggestions; detect silent failures.
**Code:** `agents/agent_09_report.py`. **Run:** `python main.py --run report` / `--run health`.
**Report (Mon 08:30):** funnel for the window plus all-time cohorts by angle, persona and source, shown on the dashboard's Report page (7/30/90 day windows) and posted as an alert; also written to a Sheet tab if a Sheet is configured. Primary metric is booked calls.
**Suggestions:** STOP launches if bounce rate is above 2%; pause a segment with 20 or more launched and zero results; double down on the best segment.
**Health (every 6h):** alerts when an agent's last successful run is older than its expected max age (`EXPECTED_MAX_AGE_H`). `/health` and the dashboard's Health page expose the same stale list, recent failures and the safety switches (live send, caps, secrets set).
**Edge cases:** right after deploy every agent shows stale until its first run. Act on suggestions manually; the system does not change weights by itself.

## Changed (2026-12-23)
- Stale-agent alerts moved to the healer (agent 10), which re-runs or catches up what it safely can. Right after a restart an agent that never ran is not counted stale until its window has passed.
- The weekly report alert ends with a self-healing digest.
