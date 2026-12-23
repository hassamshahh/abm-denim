# 07 Sender and LinkedIn Queue

**Objective:** push approved, verified contacts into the Instantly campaign and queue LinkedIn tasks.
**Code:** `agents/agent_07_sender.py`, `integrations/instantly.py`.
**Launch gates (all re-checked at send time):** `is_sendable`, not suppressed, account contact cap, lint pass, `DAILY_LAUNCH_CAP` (15), one contact per account per run, `SENDER_NAME` and `SENDER_POSTAL_ADDRESS` set.
**Dry-run:** unless `EMAIL_AUTO_SEND=true` the agent only logs what it would send.
**Instantly payload:** per-lead `custom_variables` (`subject_1`, `body_1..4`, `footer`). The campaign template is documented in `integrations/instantly.py`.
**LinkedIn:** connect task at +1 day, DM at +8 days. The dashboard's LinkedIn page lists due tasks straight from the database; you send by hand and click Done or Skip. The `linkedin` job only mirrors to a Sheet if `ABM_SHEET_ID` is set.
**Edge cases:** Instantly API errors leave the sequence approved for the next hour's retry. Confirm the v2 payload with one real test lead before the first launch.
**Added 2026-12-22:** `ACCOUNT_CONTACT_GAP_DAYS` (7) between sequences for two people at the same company; catch-all launches capped at 20% of the daily cap. Instantly campaign `0f975187-f419-4dad-8f7f-fbbeebfd7bef` was created as a DRAFT by `scripts/create_instantly_campaign.py` (Mon-Fri 09:00-16:00 America/Detroit, plain text, no open/link tracking, stop on reply and for the whole company, 4 inboxes). Lead copy is HTML-escaped with `<br/>` line breaks (`instantly.as_html`). Activate it in Instantly only at launch.

## Audit fixes (2026-12-23)
- Once anyone at a company replies or unsubscribes, colleagues' approved sequences are set to `held` and never launched (Instantly's stop-for-company only covers leads already in the campaign).
- Launches stop while `pause:launch` is set (bounce brake or the dashboard's emergency stop). Only a human resumes.
- Footer no longer repeats the sender's name (the body is already signed).
