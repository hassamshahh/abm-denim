# 08 Reply Handler (and webhooks)

**Objective:** capture replies, bounces, unsubscribes and Cal.com bookings; draft replies for you to send.
**Code:** `agents/agent_08_replies.py`, `integrations/webhooks.py`, `server.py`.
**Endpoints:** `POST /webhooks/instantly` (header `X-Webhook-Secret` or `?token=`), `POST /webhooks/calcom` (HMAC-SHA256 of the raw body in `X-Cal-Signature-256`). Both return 401 when the secret is unset or wrong.
**Ingest:** idempotent (event id / booking uid). Bounce: contact `verify_status="invalid"` plus suppression. Unsubscribe: suppression. Booking: matched to a contact by email, then account domain; alerts on booked and cancelled.
**Process (every 5 min):** classify (regex fast paths for unsubscribe and out-of-office, else Claude JSON). After 3 failed attempts the reply becomes `needs_human` and you get an alert. Hot replies (interested, quote request, referral) alert immediately.
**Drafts:** linted in reply mode (pricing is "agreed on a call", never a figure). The Cal.com link is added for link categories. A draft that cannot pass lint is left blank. Drafts show on the dashboard's Replies page (Mark handled button) and are **never auto-sent**.
**Edge cases:** if payloads are mis-parsed, take the raw payload from the logs and fix `parse_instantly` / `parse_calcom`, then add a test.

## Audit fixes (2026-12-23)
- `not_interested` suppresses the company's whole domain (not free-mail domains), not just the address.
- Unclassifiable replies are logged as `reply_unclassified` (escalated once); hot replies unanswered for 24h are escalated by the healer.
- Guardrails now also catch price figures in words ("8 dollars", "20 percent below"), "samples are on us", founding years, decades, singular MOQ wording ("500-piece", "1,000 pair", "800 jeans"), deadline pressure and "only take N brands" scarcity.
