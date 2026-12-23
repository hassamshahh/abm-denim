"""Always-on web process (Railway): webhook endpoints + the cron scheduler in one process.

  POST /webhooks/instantly   header X-Webhook-Secret (or ?token=) == INSTANTLY_WEBHOOK_SECRET
  POST /webhooks/calcom      X-Cal-Signature-256 HMAC of raw body with CALCOM_WEBHOOK_SECRET
  /dashboard/*               web UI for approvals, replies, LinkedIn queue, pipeline, report
  GET  /health               liveness + stale-agent summary (used by Railway healthcheck)

Both webhook endpoints reject everything if their secret is not configured.
Run a SINGLE replica: the scheduler lives inside this process.
"""
import json
import logging
import os
from contextlib import asynccontextmanager

from apscheduler.schedulers.background import BackgroundScheduler
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import RedirectResponse

import dashboard
from agents import agent_08_replies, agent_09_report
from config import get_config
from db import create_all_tables
from integrations import webhooks

logger = logging.getLogger("server")


@asynccontextmanager
async def lifespan(app: FastAPI):
    logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"),
                        format="%(asctime)s | %(levelname)s | %(name)s | %(message)s")
    create_all_tables()
    sched = None
    if os.getenv("DISABLE_SCHEDULER", "false").lower() != "true":
        from main import build_jobs
        sched = BackgroundScheduler(timezone=get_config().timezone)
        build_jobs(sched)
        sched.start()
        logger.info("Scheduler started inside web process")
    yield
    if sched:
        sched.shutdown(wait=False)


app = FastAPI(title="ABM Denim outbound", lifespan=lifespan)
app.include_router(dashboard.router)       # /dashboard/*: password-protected UI (locked until DASHBOARD_PASSWORD set)


@app.get("/", include_in_schema=False)
def root():
    return RedirectResponse("/dashboard/", status_code=303)


@app.get("/health")
def health():
    return {"ok": True, "stale_agents": list(agent_09_report.stale_agents().keys())}


@app.post("/webhooks/instantly")
async def instantly_hook(request: Request, token: str | None = None):
    provided = request.headers.get("x-webhook-secret") or token
    if not webhooks.secrets_match(get_config().instantly_webhook_secret, provided):
        raise HTTPException(status_code=401, detail="unauthorized")
    try:
        payload = await request.json()
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise HTTPException(status_code=400, detail="invalid json")
    if not isinstance(payload, dict):
        return {"status": "ignored"}
    ev = webhooks.parse_instantly(payload)
    if ev is None:
        return {"status": "ignored"}
    return {"status": agent_08_replies.ingest_instantly(ev)}


@app.post("/webhooks/calcom")
async def calcom_hook(request: Request):
    raw = await request.body()
    sig = request.headers.get("x-cal-signature-256")
    if not webhooks.verify_calcom_signature(raw, sig, get_config().calcom_webhook_secret):
        raise HTTPException(status_code=401, detail="bad signature")
    try:
        payload = json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise HTTPException(status_code=400, detail="invalid json")
    if not isinstance(payload, dict):
        return {"status": "ignored"}
    ev = webhooks.parse_calcom(payload)
    if ev is None:
        return {"status": "ignored"}
    return {"status": agent_08_replies.ingest_calcom(ev)}
