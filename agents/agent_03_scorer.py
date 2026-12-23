"""Agent 03: Account Scorer. Pure scoring function + DB runner.

Rubric (100 pts, pass >= MIN_ACCOUNT_SCORE): see config.SCORE_WEIGHTS.
Any disqualifier => rejected regardless of score.
`verified_contact` (10 pts) is awarded after Agent 04 finds a sendable contact, so
pre-enrichment the max is 90; the pass threshold is applied to the pre-contact score
scaled to 100 so accounts are not blocked waiting on contacts.
"""
from agents.common import tracked
from config import ICP, SCORE_WEIGHTS, get_config
from db import Account, get_session

PRE_CONTACT_MAX = 100 - SCORE_WEIGHTS["verified_contact"]


def score_account(a: Account, has_verified_contact: bool = False) -> tuple[int, dict]:
    w = SCORE_WEIGHTS
    b: dict[str, int] = {}

    b["imports_denim_offshore"] = w["imports_denim_offshore"] if a.imports_denim_offshore else 0

    pcs = a.est_pcs_per_run
    if pcs is not None and ICP["min_pcs_per_run"] <= pcs <= ICP["max_pcs_per_run"] * 2:
        vol = w["volume_fit"]
    elif pcs is not None and pcs >= ICP["min_pcs_per_run"] * 0.5:
        vol = w["volume_fit"] // 2
    else:
        vol = 0
    if a.est_revenue_usd is not None and a.est_revenue_usd >= ICP["min_annual_revenue_usd"]:
        vol = max(vol, w["volume_fit"] // 2) if vol == 0 else vol
    b["volume_fit"] = vol

    n_signals = len(a.burned_signals or [])
    b["burned_signal"] = w["burned_signal"] if n_signals >= 2 else (w["burned_signal"] * 3 // 4 if n_signals == 1 else 0)
    b["mens_jeans_core"] = w["mens_jeans_core"] if a.mens_jeans_core else 0
    b["segment_fit"] = w["segment_fit"] if a.segment in ICP["segments"] else 0
    b["verified_contact"] = w["verified_contact"] if has_verified_contact else 0
    return sum(b.values()), b


def passes(a: Account, score: int, threshold: int, has_contact: bool) -> bool:
    if a.disqualifiers:
        return False
    # Before contacts exist, compare on the 90-pt scale.
    effective = score if has_contact else round(score * 100 / PRE_CONTACT_MAX)
    return effective >= threshold


@tracked("03_scorer")
def run() -> dict:
    threshold = get_config().min_account_score
    stats = {"scored": 0, "qualified": 0, "rejected": 0}
    with get_session() as s:
        for a in s.query(Account).filter(Account.status.in_(["analysed", "scored"])):
            sc, br = score_account(a)
            a.score, a.score_breakdown = sc, br
            ok = passes(a, sc, threshold, has_contact=False)
            a.status = "qualified" if ok else "rejected"
            stats["scored"] += 1
            stats["qualified" if ok else "rejected"] += 1
    return stats
