# 06 Approval

**Objective:** human review of every sequence before it can launch.
**Where you do it:** the dashboard, `/dashboard/approvals` (code: `dashboard.py`, decision logic: `agents/agent_06_approval.py`).
**Flow (focus view, since 2026-12-23):** one sequence at a time, with the brand, contact, signals and site summary on top and editable fields below (D1 subject, D1/D4/D9/D16 emails, LinkedIn connect and DM, each with a live word/char counter against the lint limits). Approve, Reject (asks to confirm) or Save (keeps edits, stays pending); after a decision the next one opens. Keyboard: A approve, R reject, J/K or arrows next/prev, E edit. Deep link: `/dashboard/approvals?id=<seq id>`. Whatever is in the boxes when you click Approve becomes the final copy. Works on phones (sticky action bar, bottom tab bar).
**Guardrails:** approval re-lints the copy. Any issue returns "blocked: ..." and the sequence stays pending. Only a pending sequence can change, so double clicks and stale tabs are safe.
**Login:** `DASHBOARD_PASSWORD` (16+ random characters). Unset = dashboard locked. Failed logins are rate limited (5 per 5 minutes per client). Session cookie is signed, HttpOnly, SameSite=Strict and expires after 12 hours.
**Optional Sheets mirror:** only when `ABM_SHEET_ID` is set does the 10-minute `approval` job push/sync an "Approvals" tab (same rules). With no sheet it is a no-op. Do not run both UIs on the same sequences without a reason.
**Edge cases:** a blocked approval keeps your edits and reopens the same sequence. `lint_failed` sequences (failed twice) are on the "Write by hand" tab; they need a prompt fix or a hand-written sequence.
