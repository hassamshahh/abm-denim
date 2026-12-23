# 05 Personalizer

**Objective:** draft a full sequence per sendable contact: `subject_1`, `body_1..4`, `li_connect`, `li_dm`.
**Code:** `agents/agent_05_personalizer.py`, `guardrails.py`.
**Steps:** pick angle (shade, spec, reorder, hiring, default) from signals; Claude (`WRITER_MODEL`) drafts; lint; on failure retry once with the issues fed back; still failing sets state `lint_failed`.
**Requires:** `SENDER_NAME`; the agent raises without it.
**Guardrails (enforced in code):** no price/sample cost/duty/tariff, no "guaranteed", no pressure or fake countdowns, no family angle, no placeholders, nothing outside the offer (money-back, air freight, unlimited remakes, lab dip, Pantone, free samples), no shade promise (anti-guarantee line is allowed), no scarcity while `SCARCITY_ENABLED=false`. Limits: email at most 130 words, subject at most 70 chars, LI connect at most 280 chars, LI DM at most 90 words. Only "2,000 pieces" and "30 years" are allowed figures.
**Credential line:** region only (UAE, Saudi Arabia, Africa, now US). No client names.
**Edge cases:** repeated `lint_failed` means the prompt needs work; fix the prompt and add a test rather than loosening the linter.
**Learned 2026-12-22:** current models think by default, and thinking counts toward `max_tokens`. With `max_tokens=1800`, Sonnet 5.5 spent all of it thinking and returned no text, so every draft was "skipped". Now 8000 with `effort: medium` (agents 02/08 raised too, with `effort: low` for classifying). If drafts are skipped, check `stop_reason == "max_tokens"` first.

## Self-healing (2026-12-23)
- No usable draft in 3 runs: the sequence is parked as `lint_failed` and shown under Approvals > Write by hand, where it can be written, approved (same guardrails) or rejected. An API error fails the run instead (circuit breaker), so an outage never parks contacts.
