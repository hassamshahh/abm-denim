"""Google Sheets client (gspread + service account). The sheet is the human UI:
approvals tab and LinkedIn queue tab. Service-account creds come from
GOOGLE_SERVICE_ACCOUNT_B64 (Railway) or a JSON file (local). Share the sheet with the
service account's email as Editor.
"""
import base64
import json
import logging

import gspread
from google.oauth2.service_account import Credentials

from config import get_config

logger = logging.getLogger(__name__)
SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]


def _sa_info() -> dict:
    cfg = get_config()
    if cfg.google_sa_b64:
        return json.loads(base64.b64decode(cfg.google_sa_b64).decode("utf-8"))
    with open(cfg.google_sa_json, encoding="utf-8") as f:
        return json.load(f)


class SheetsClient:
    def __init__(self):
        cfg = get_config()
        if not cfg.sheet_id:
            raise RuntimeError("ABM_SHEET_ID is not set")
        self.ss = gspread.authorize(
            Credentials.from_service_account_info(_sa_info(), scopes=SCOPES)).open_by_key(cfg.sheet_id)

    def tab(self, name: str, headers: list[str]):
        try:
            ws = self.ss.worksheet(name)
        except gspread.exceptions.WorksheetNotFound:
            ws = self.ss.add_worksheet(title=name, rows=2000, cols=max(len(headers), 20))
        if not ws.row_values(1):
            ws.insert_row(headers, index=1)
            ws.freeze(rows=1)
        return ws

    def existing_ids(self, ws, col: int = 1) -> set[str]:
        return set(ws.col_values(col)[1:])

    def dropdown(self, ws, col_index: int, values: list[str]) -> None:
        try:
            self.ss.batch_update({"requests": [{"setDataValidation": {
                "range": {"sheetId": ws.id, "startRowIndex": 1, "endRowIndex": 5000,
                          "startColumnIndex": col_index, "endColumnIndex": col_index + 1},
                "rule": {"condition": {"type": "ONE_OF_LIST",
                                       "values": [{"userEnteredValue": v} for v in values]},
                         "showCustomUi": True, "strict": False}}}]})
        except Exception as e:
            logger.warning("dropdown failed (non-critical): %s", e)
