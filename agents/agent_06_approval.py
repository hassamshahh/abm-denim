"""Agent 06: Approval (Google Sheets human-in-the-loop).

push: pending sequences -> "Approvals" tab, one row per contact.
sync: read DECISION back. The email/LinkedIn cells are editable in place; whatever is
in the cells at approval time becomes the final copy and is re-linted. A row that
breaks a guardrail is marked `blocked: ...` and stays unapproved until fixed.
"""
import logging
from datetime import datetime

from agents.common import tracked
from config import get_config
from db import Account, Contact, Sequence, get_session
from guardrails import SEQUENCE_KEYS, lint_sequence
from integrations.sheets import SheetsClient

logger = logging.getLogger(__name__)

TAB = "Approvals"
STEP_COLUMNS = {   # sheet header -> sequence key (editable cells)
    "D1 Subject": "subject_1", "D1 Email": "body_1", "D4 Email": "body_2",
    "D9 Email": "body_3", "D16 Email": "body_4",
    "LinkedIn Connect (D2)": "li_connect", "LinkedIn DM (D8)": "li_dm",
}
HEADERS = ["Sequence ID", "Company", "Contact", "Title", "Persona", "Angle", "Score", "Email",
           *STEP_COLUMNS.keys(), "DECISION", "Status"]
DECISIONS = ["Approve", "Reject"]
assert set(STEP_COLUMNS.values()) == set(SEQUENCE_KEYS)


def decision_to_update(decision: str, row_steps: dict) -> tuple[str, dict | None, str]:
    """Pure: (state, final_steps, status_text) for one sheet row."""
    d = decision.strip().lower()
    if d.startswith("reject"):
        return "rejected", None, "synced: rejected"
    if d.startswith("approve"):
        issues = lint_sequence(row_steps)
        if issues:
            return "pending", None, "blocked: " + " | ".join(issues[:4])
        return "approved", row_steps, "synced: approved"
    return "pending", None, f"blocked: unknown decision '{decision}'"


def apply_decision(seq_id: int, decision: str, row_steps: dict) -> str:
    """Apply one approve/reject decision to the database (used by the dashboard).

    Same rules as the sheet sync: approval re-lints the (possibly edited) copy and is
    blocked on any issue. Only a still-pending sequence can change. Returns a status line.
    """
    with get_session() as s:
        q = s.get(Sequence, seq_id)
        if q is None:
            return "blocked: sequence not found"
        if q.state not in ("pending", "lint_failed"):      # lint_failed = written/fixed by hand
            return f"blocked: already {q.state}"
        state, final, status_text = decision_to_update(decision, row_steps)
        if state == "approved":
            q.state, q.final_steps, q.approved_at = "approved", final, datetime.utcnow()
        elif state == "rejected":
            q.state = "rejected"
        return status_text


@tracked("06_approval")
def run() -> dict:
    """Sheet sync. A no-op unless ABM_SHEET_ID is set (the dashboard is the default UI)."""
    stats = {"pushed": 0, "approved": 0, "rejected": 0, "blocked": 0}
    if not get_config().sheet_id:
        return {**stats, "skipped": "no sheet configured (use the dashboard)"}
    sheets = SheetsClient()
    ws = sheets.tab(TAB, HEADERS)

    # --- push ---
    with get_session() as s:
        pending = s.query(Sequence).filter_by(state="pending", sheet_pushed=False).all()
        rows, ids = [], []
        for q in pending:
            c = s.get(Contact, q.contact_id)
            a = s.get(Account, c.account_id)
            rows.append([q.id, a.name or a.domain, c.name or "", c.title or "", c.persona or "",
                         q.angle or "", a.score or "", c.email or "",
                         *[q.steps.get(k, "") for k in STEP_COLUMNS.values()], "", "pending"])
            ids.append(q.id)
        if rows:
            ws.append_rows(rows, value_input_option="RAW")
            sheets.dropdown(ws, HEADERS.index("DECISION"), DECISIONS)
            for q in pending:
                q.sheet_pushed = True
            stats["pushed"] = len(rows)

    # --- sync ---
    for i, rec in enumerate(ws.get_all_records()):
        decision = str(rec.get("DECISION", "")).strip()
        if not decision or str(rec.get("Status", "")).lower().startswith("synced"):
            continue
        row_steps = {key: str(rec.get(col, "")).strip() for col, key in STEP_COLUMNS.items()}
        state, final, status_text = decision_to_update(decision, row_steps)
        try:
            seq_id = int(rec["Sequence ID"])
        except (ValueError, KeyError):
            continue
        with get_session() as s:
            q = s.get(Sequence, seq_id)
            if q is None:
                continue
            if state == "approved":
                q.state, q.final_steps, q.approved_at = "approved", final, datetime.utcnow()
                stats["approved"] += 1
            elif state == "rejected":
                q.state = "rejected"
                stats["rejected"] += 1
            else:
                stats["blocked"] += 1
        ws.update_cell(i + 2, HEADERS.index("Status") + 1, status_text)
    return stats
