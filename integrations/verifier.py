"""Two-step email verification (mandatory gate).

1. MillionVerifier. `ok` -> valid. `invalid`/`disposable` -> invalid.
2. `catch_all` / `unknown` / `error` -> second opinion from Reoon. `safe` passes; Reoon `catch_all`
   is stored as catch_all (sendable only when Apollo verified it, capped in the sender).
Anything else is NOT sendable. If a provider key is missing, the result is `unknown`
(fail closed): nothing is ever sent unverified.

`error=True` means no provider could give an answer (out of credits, outage, missing key).
The caller then leaves the email unverified and retries it later, instead of stamping it
`unknown` for 30 days.

Provider response formats (verify against current docs at setup time):
  MillionVerifier: GET https://api.millionverifier.com/api/v3/?api=KEY&email=E
                   -> {"result": "ok|catch_all|unknown|invalid|disposable|error"}
  Reoon:           GET https://emailverifier.reoon.com/api/v1/verify?email=E&key=KEY&mode=power
                   -> {"status": "safe|invalid|disposable|catch_all|role_account|..."}
"""
import logging
from dataclasses import dataclass

import httpx

from config import get_config

logger = logging.getLogger(__name__)

MV_URL = "https://api.millionverifier.com/api/v3/"
REOON_URL = "https://emailverifier.reoon.com/api/v1/verify"


@dataclass
class VerifyResult:
    status: str        # valid | catch_all | invalid | risky | unknown
    provider: str      # millionverifier | reoon | none
    error: bool = False   # True = no provider could answer; retry later


def _mv(email: str, key: str) -> str:
    r = httpx.get(MV_URL, params={"api": key, "email": email}, timeout=30)
    r.raise_for_status()
    return str(r.json().get("result", "error")).lower()


def _reoon(email: str, key: str) -> str:
    r = httpx.get(REOON_URL, params={"email": email, "key": key, "mode": "power"}, timeout=60)
    r.raise_for_status()
    return str(r.json().get("status", "unknown")).lower()


def map_mv(result: str) -> str:
    """MillionVerifier result -> valid | invalid | recheck."""
    if result == "ok":
        return "valid"
    if result in ("invalid", "disposable"):
        return "invalid"
    return "recheck"       # catch_all, unknown, error


def map_reoon(status: str) -> str:
    """Reoon status -> valid | invalid | risky. Only `safe` is valid."""
    if status == "safe":
        return "valid"
    if status in ("invalid", "disposable", "spamtrap"):
        return "invalid"
    if status == "catch_all":
        return "catch_all"  # sendable only if Apollo also verified it (db.is_catch_all_sendable)
    return "risky"         # role_account, inbox_full, unknown...


def verify_email(email: str) -> VerifyResult:
    cfg = get_config()
    email = (email or "").strip().lower()
    if "@" not in email:
        return VerifyResult("invalid", "none")

    step1 = "recheck"
    if cfg.millionverifier_key:
        try:
            raw = _mv(email, cfg.millionverifier_key)
            step1 = map_mv(raw)
        except Exception as e:
            logger.warning(f"MillionVerifier failed for {email}: {e}")
        if step1 in ("valid", "invalid"):
            return VerifyResult(step1, "millionverifier")
    else:
        logger.warning("MILLIONVERIFIER_API_KEY not set: trying Reoon only")

    if not cfg.reoon_key:
        return VerifyResult("unknown", "millionverifier" if cfg.millionverifier_key else "none", error=True)
    try:
        return VerifyResult(map_reoon(_reoon(email, cfg.reoon_key)), "reoon")
    except Exception as e:
        logger.warning(f"Reoon failed for {email}: {e}")
        return VerifyResult("unknown", "reoon", error=True)
