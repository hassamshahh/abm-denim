"""Shared agent plumbing: run tracking (health rows), pause switches, circuit breaker.

Failures are reported to the self-healing log (selfheal.record), which decides whether a human
is alerted. `alert` is re-exported for direct notifications (hot replies, bookings, reports).
"""
import functools
import logging
import threading
import traceback
from datetime import datetime

from db import AgentRun, get_session
from selfheal import alert, pause, paused, record, resolve

logger = logging.getLogger(__name__)

__all__ = ["alert", "tracked", "text_of"]

# Agents that spend money on every run (Apify, Claude, Apollo, verifiers). After
# CIRCUIT_BREAK consecutive failures they are paused instead of retried forever.
COSTLY = {"01_sourcer", "02_pain", "04_enricher", "05_personalizer"}
CIRCUIT_BREAK = 5
# Agents that run once a day or less: a single failure is worth an alert.
RARE = {"01_sourcer", "07_sender", "07_linkedin_queue", "09_report"}

_lock = threading.Lock()
_running: set[str] = set()


def consecutive_failures(agent_name: str, limit: int = CIRCUIT_BREAK) -> int:
    with get_session() as s:
        runs = (s.query(AgentRun).filter(AgentRun.agent == agent_name, AgentRun.finished_at.isnot(None))
                .order_by(AgentRun.id.desc()).limit(limit).all())
    n = 0
    for r in runs:
        if r.ok:
            break
        n += 1
    return n


def _finish(run_id: int, ok: bool, stats: dict, err: str | None) -> None:
    with get_session() as s:
        r = s.get(AgentRun, run_id)
        r.finished_at, r.ok, r.stats, r.error = datetime.utcnow(), ok, stats, err


def tracked(agent_name: str, alert_on_zero: bool = False):
    """Record every run in agent_runs; honour pause switches; never let two copies run at once;
    report failures to the self-healing log; trip the circuit breaker on paid agents."""
    def deco(fn):
        @functools.wraps(fn)
        def wrapper(*a, **kw):
            with _lock:
                if agent_name in _running:
                    logger.info("%s already running: skipped", agent_name)
                    return {"skipped": "already running"}
                _running.add(agent_name)
            try:
                with get_session() as s:
                    run = AgentRun(agent=agent_name)
                    s.add(run)
                    s.flush()
                    run_id = run.id
                reason = paused(f"agent:{agent_name}")
                if reason:
                    stats = {"skipped": f"paused: {reason}"}
                    _finish(run_id, True, stats, None)     # counts as a run: the pause is the incident
                    return stats
                try:
                    stats = fn(*a, **kw) or {}
                    ok, err = True, None
                    if alert_on_zero and not any(v for v in stats.values() if isinstance(v, int)):
                        alert(f"{agent_name} ran but produced zero output: {stats}")
                except Exception:
                    stats, ok, err = {}, False, traceback.format_exc()
                _finish(run_id, ok, stats, err)
                if ok:
                    resolve("agent_failed", agent_name, "auto: next run succeeded")
                else:
                    _on_failure(agent_name, err)
                return stats
            finally:
                with _lock:
                    _running.discard(agent_name)
        return wrapper
    return deco


def _on_failure(agent_name: str, err: str) -> None:
    n = consecutive_failures(agent_name)
    last_line = err.strip().splitlines()[-1][:300] if err.strip() else "unknown error"
    record("agent_failed", agent_name, detail=f"{n} failure(s) in a row. {last_line}\n\n{err[-1200:]}",
           escalate_after=1 if agent_name in RARE else None if n < 3 else 1)
    if agent_name in COSTLY and n >= CIRCUIT_BREAK:
        if pause(f"agent:{agent_name}", f"circuit breaker: {n} failures in a row: {last_line}"):
            record("agent_paused", agent_name, detail=f"{n} failures in a row. Last error: {last_line}",
                   action=f"Paused {agent_name}. It will not run again until you press Resume.")


def text_of(msg) -> str:
    """Concatenate the text blocks of a Claude response, skipping thinking/tool blocks.
    (Some models return a thinking block first, so content[0].text is not safe.)"""
    return "".join(getattr(b, "text", "") or "" for b in msg.content if getattr(b, "type", "text") == "text")
