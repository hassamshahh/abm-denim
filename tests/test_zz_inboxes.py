"""Inboxes page, date ranges and the healer inbox/DNS check, with Instantly + DNS faked."""
import os
import sys
from datetime import date, datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")
os.environ.setdefault("SENDER_NAME", "Test Sender")
os.environ["DISABLE_SCHEDULER"] = "true"
os.environ["DASHBOARD_PASSWORD"] = "correct-horse-battery"

import pytest                                                         # noqa: E402
from fastapi.testclient import TestClient                             # noqa: E402

import config                                                         # noqa: E402
import dashboard                                                      # noqa: E402
import inboxes                                                        # noqa: E402
import selfheal                                                       # noqa: E402
from agents import agent_10_healer as a10                             # noqa: E402
from db import Incident, create_all_tables, get_session              # noqa: E402
from integrations import instantly                                    # noqa: E402

create_all_tables()
TODAY = date(2026, 12, 23)


def _acc(email, status=1, warm=1, score=100):
    return {"email": email, "status": status, "warmup_status": warm, "stat_warmup_score": score,
            "daily_limit": 30, "setup_pending": False, "provider_code": 2,
            "timestamp_warmup_start": "2026-12-22T09:00:00Z", "warmup": {"limit": 10}}


@pytest.fixture
def fake(monkeypatch):
    monkeypatch.setenv("INSTANTLY_API_KEY", "test-key")
    monkeypatch.setenv("INSTANTLY_CAMPAIGN_ID", "camp-1")
    config._cfg = None
    inboxes.clear_cache()
    state = {"accounts": [_acc("a@one.com"), _acc("b@one.com"), _acc("c@two.com")],
             "dns_ok": True, "calls": 0}
    days = {str(TODAY - timedelta(days=i)): {"sent": 2, "landed_inbox": 2, "received": 20} for i in range(40)}

    def accounts():
        state["calls"] += 1
        return state["accounts"]
    monkeypatch.setattr(instantly, "list_accounts", accounts)
    monkeypatch.setattr(instantly, "warmup_analytics", lambda emails: {
        "email_date_data": {e: days for e in emails},
        "aggregate_data": {a["email"]: {"health_score": a["stat_warmup_score"]} for a in state["accounts"]}})
    monkeypatch.setattr(instantly, "get_campaign", lambda: {"name": "Order Ten", "status": 0})
    monkeypatch.setattr(instantly, "campaign_overview", lambda a, b: {"emails_sent_count": 40, "bounced_count": 1,
                                                                      "reply_count_unique": 3})
    monkeypatch.setattr(instantly, "campaign_daily", lambda a, b: [{"date": a, "sent": 5}])
    monkeypatch.setattr(inboxes, "local_today", lambda: TODAY)
    monkeypatch.setattr(inboxes, "check_dns", lambda d, p=None: {
        "mx": (True, "smtp.google.com"), "spf": (True, "v=spf1"),
        "dkim": (True, "selector google") if state["dns_ok"] else (False, "no DKIM key found"),
        "dmarc": (True, "policy none")})
    yield state
    inboxes.clear_cache()
    config._cfg = None


def client():
    from server import app
    c = TestClient(app)
    r = c.post("/dashboard/login", data={"password": "correct-horse-battery"}, follow_redirects=False)
    assert r.status_code == 303
    return c


def test_range_dates_and_unknown_fallback():
    assert inboxes.range_dates("3d", TODAY) == (TODAY - timedelta(days=2), TODAY)
    assert inboxes.range_dates("1y", TODAY)[0] == TODAY - timedelta(days=364)
    assert inboxes.range_key("bogus") == "7d"


def test_snapshot_filters_by_range_and_caches(fake):
    s3 = inboxes.snapshot("3d")
    assert len(s3["warmup_days"]) == 3 and s3["inboxes"][0]["range"]["sent"] == 6
    s30 = inboxes.snapshot("30d")
    assert len(s30["warmup_days"]) == 30
    assert fake["calls"] == 1                     # accounts cached across both calls
    inboxes.snapshot("3d", fresh=True)
    assert fake["calls"] == 2
    assert set(s3["domains"]) == {"one.com", "two.com"}


def test_problems_flags_bad_inboxes():
    ib = [{"email": "x@a.com", "status": -1, "warmup_status": 1, "setup_pending": False, "health": 100},
          {"email": "y@a.com", "status": 1, "warmup_status": 0, "setup_pending": False, "health": 80},
          {"email": "z@a.com", "status": 1, "warmup_status": 1, "setup_pending": False, "health": 98}]
    bad = dict(inboxes.problems(ib))
    assert "connection error" in bad["x@a.com"]
    assert "warmup paused" in bad["y@a.com"] and "80%" in bad["y@a.com"]
    assert "z@a.com" not in bad


def test_inboxes_page_and_ranges(fake):
    c = client()
    r = c.get("/dashboard/inboxes?range=90d")
    assert r.status_code == 200
    t = r.text
    for want in ("one.com", "two.com", "a@one.com", "DKIM", "Quarter", "data-live", "draft", "Warmup emails sent"):
        assert want in t, want
    assert 'href="/dashboard/inboxes?range=1y"' in t
    for path in ("/dashboard/?range=3d", "/dashboard/?range=1y", "/dashboard/report?range=90d",
                 "/dashboard/report?days=7", "/dashboard/?range=nonsense"):
        assert c.get(path).status_code == 200, path
    assert "Sending (last 3 days)" in c.get("/dashboard/?range=3d").text


def test_inboxes_page_survives_instantly_down(fake, monkeypatch):
    def boom():
        raise instantly.InstantlyError("Instantly 503: down")
    monkeypatch.setattr(instantly, "list_accounts", boom)
    c = client()
    assert "not answering" in c.get("/dashboard/inboxes").text
    assert c.get("/dashboard/").status_code == 200


def test_healer_inbox_and_dns_incidents(fake):
    fake["accounts"][1] = _acc("b@one.com", status=-1)
    fake["dns_ok"] = False
    out = a10.check_inboxes(datetime.utcnow())
    assert out.startswith("2/3 inboxes ok") and "2 domain(s)" in out
    with get_session() as s:
        open_ = {(i.kind, i.subject) for i in s.query(Incident).filter(Incident.status == "open")}
    assert ("inbox_problem", "b@one.com") in open_
    assert ("domain_dns", "one.com") in open_ and ("domain_dns", "two.com") in open_
    # fixed -> auto-resolved
    fake["accounts"][1] = _acc("b@one.com")
    fake["dns_ok"] = True
    inboxes.clear_cache()
    a10.check_inboxes(datetime.utcnow())
    with get_session() as s:
        still = s.query(Incident).filter(Incident.status != "resolved",
                                         Incident.kind.in_(["inbox_problem", "domain_dns"])).count()
    assert still == 0


def test_healer_pauses_launch_when_no_inbox_can_send(fake, monkeypatch):
    monkeypatch.setenv("EMAIL_AUTO_SEND", "true")
    config._cfg = None
    selfheal.resume("launch")
    fake["accounts"][:] = [_acc("a@one.com", warm=-1), _acc("c@two.com", status=2)]
    a10.check_inboxes(datetime.utcnow())
    assert selfheal.paused("launch")
    selfheal.resume("launch")
