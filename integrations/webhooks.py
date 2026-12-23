"""Webhook helpers: authentication + defensive payload parsing for Instantly and Cal.com.

Both endpoints FAIL CLOSED: if the secret is not configured, every request is rejected.
(The Designfy system skipped verification when no secret was set; we do not.)

Payload field names below follow the providers' docs as I know them. Parsing is
deliberately tolerant (several key spellings) and should be confirmed against one real
test event per provider at setup.
"""
import hashlib
import hmac
import re
from datetime import datetime


def secrets_match(expected: str, provided: str | None) -> bool:
    if not expected or not provided:
        return False
    return hmac.compare_digest(expected.encode(), provided.encode())


def verify_calcom_signature(raw_body: bytes, signature: str | None, secret: str) -> bool:
    """Cal.com signs the raw body with HMAC-SHA256 (hex) in X-Cal-Signature-256."""
    if not secret or not signature:
        return False
    expected = hmac.new(secret.encode(), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature.strip())


def _strip_html(html: str) -> str:
    text = re.sub(r"(?is)<(script|style).*?</\1>", " ", html or "")
    text = re.sub(r"(?s)<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def _quoted_reply_cut(text: str) -> str:
    """Keep only the newest message: cut at the first quoted-history marker."""
    cut = re.split(r"(?im)^\s*(on .{5,80} wrote:|-{2,}\s*original message|from:\s.+@)", text, maxsplit=1)[0]
    return cut.strip() or text.strip()


def parse_instantly(payload: dict) -> dict | None:
    """Normalise an Instantly webhook to {event_id, kind, email, text} or None to ignore."""
    etype = str(payload.get("event_type") or payload.get("event") or "").lower()
    email = str(payload.get("lead_email") or payload.get("email") or "").strip().lower()
    if not email or "@" not in email:
        return None
    if "reply" in etype:
        kind = "reply"
    elif "bounce" in etype:
        kind = "bounce"
    elif "unsubscribe" in etype:
        kind = "unsubscribe"
    else:
        return None
    text = str(payload.get("reply_text") or payload.get("reply_text_snippet") or "")
    if not text and payload.get("reply_html"):
        text = _strip_html(str(payload["reply_html"]))
    text = _quoted_reply_cut(text)[:6000]
    stamp = str(payload.get("timestamp") or payload.get("created_at") or "")
    raw_id = payload.get("id") or payload.get("event_id") or f"{kind}|{email}|{stamp}|{text[:60]}"
    event_id = hashlib.sha1(f"instantly|{raw_id}".encode()).hexdigest()
    return {"event_id": event_id, "kind": kind, "email": email, "text": text}


def parse_calcom(payload: dict) -> dict | None:
    """Normalise a Cal.com webhook to {uid, status, email, name, start} or None to ignore."""
    trigger = str(payload.get("triggerEvent") or "").upper()
    if trigger not in ("BOOKING_CREATED", "BOOKING_CANCELLED", "BOOKING_RESCHEDULED"):
        return None
    body = payload.get("payload") or {}
    attendees = body.get("attendees") or []
    att = attendees[0] if attendees else {}
    uid = str(body.get("uid") or "")
    email = str(att.get("email") or "").strip().lower()
    if not uid or not email:
        return None
    start = None
    raw_start = body.get("startTime")
    if raw_start:
        try:
            start = datetime.fromisoformat(str(raw_start).replace("Z", "+00:00")).replace(tzinfo=None)
        except ValueError:
            start = None
    return {"uid": uid, "status": "cancelled" if trigger == "BOOKING_CANCELLED" else "booked",
            "email": email, "name": att.get("name") or "", "start": start}
