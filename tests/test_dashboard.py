import os
import sys
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["DATABASE_URL"] = "sqlite:///:memory:"
os.environ["SENDER_NAME"] = "Test Sender"
os.environ["DISABLE_SCHEDULER"] = "true"
os.environ["DASHBOARD_PASSWORD"] = "correct-horse-battery"
os.environ.pop("ABM_SHEET_ID", None)

import pytest                                                         # noqa: E402
from fastapi.testclient import TestClient                             # noqa: E402

import config                                                         # noqa: E402
import dashboard                                                      # noqa: E402
from agents import agent_06_approval as a6                            # noqa: E402
from agents import agent_07_sender as a7                              # noqa: E402
from db import (Account, Contact, LinkedInTask, Reply, Sequence, create_all_tables,  # noqa: E402
                get_session)

config._cfg = None
create_all_tables()
_n = [0]

CLEAN = {
    "subject_1": "Order ten is the test",
    "body_1": "Hi Sam, order one is easy. Order ten is the test. We make men's jeans to a signed spec, "
              "so the tenth order matches the first. Reply with your volume per run, your deadline and who makes your jeans now.",
    "body_2": "Hi Sam, a quick follow up. We do not promise an identical shade, we promise a signed spec and weekly floor reports. "
              "We have made jeans for over 30 years for brands in the UAE, Saudi Arabia and Africa, and now in the US.",
    "body_3": "Hi Sam, want a live video walk of our floor before anything else?",
    "body_4": "Hi Sam, last note from me. Who handles sourcing at your brand?",
    "li_connect": "Hi Sam, I make men's jeans and follow what you are building. Happy to connect.",
    "li_dm": "Thanks for connecting. A Program File is a signed spec for each style, so a reorder matches the first run.",
}


def seed_pending(steps=None):
    _n[0] += 1
    dom = f"dashbrand{_n[0]}.com"
    with get_session() as s:
        a = Account(domain=dom, name=f"Dash{_n[0]}", source="google", status="enriched", score=77,
                    sources_seen=[], import_origins=[], burned_signals=[{"type": "shade", "evidence": "x"}],
                    disqualifiers=[], score_breakdown={"volume_fit": 20})
        s.add(a)
        s.flush()
        c = Contact(account_id=a.id, name="Sam Lee", title="Founder", persona="founder", email=f"sam@{dom}",
                    verify_status="valid", verified_at=datetime.utcnow())
        s.add(c)
        s.flush()
        q = Sequence(contact_id=c.id, angle="shade", steps=steps or dict(CLEAN), state="pending")
        s.add(q)
        s.flush()
        return q.id, c.id, a.id


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("DASHBOARD_PASSWORD", "correct-horse-battery")
    config._cfg = None
    dashboard._fails.clear()
    from server import app
    return TestClient(app, follow_redirects=False)


@pytest.fixture
def authed(client):
    r = client.post("/dashboard/login", content="password=correct-horse-battery",
                    headers={"content-type": "application/x-www-form-urlencoded"})
    assert r.status_code == 303 and "abm_session" in r.headers["set-cookie"]
    assert "httponly" in r.headers["set-cookie"].lower() and "samesite=strict" in r.headers["set-cookie"].lower()
    return client


def form(**kw):
    from urllib.parse import urlencode
    return {"content": urlencode(kw), "headers": {"content-type": "application/x-www-form-urlencoded"}}


# ---------- auth ----------

def test_locked_when_password_unset(client, monkeypatch):
    monkeypatch.setenv("DASHBOARD_PASSWORD", "")
    config._cfg = None
    assert client.get("/dashboard/").status_code == 503
    assert client.post("/dashboard/login", **form(password="")).status_code == 503


def test_pages_require_login(client):
    for p in ["", "approvals", "replies", "linkedin", "pipeline", "report", "health", "account/1"]:
        r = client.get(f"/dashboard/{p}")
        assert r.status_code == 303 and r.headers["location"] == "/dashboard/login", p
    assert client.post("/dashboard/approvals/1", **form(decision="approve")).status_code == 303
    assert client.post("/dashboard/replies/1/handled").status_code == 303


def test_wrong_password_and_rate_limit(client):
    for _ in range(dashboard.MAX_FAILS):
        r = client.post("/dashboard/login", **form(password="nope"))
        assert r.status_code == 303 and "abm_session" not in r.headers.get("set-cookie", "")
    assert client.post("/dashboard/login", **form(password="correct-horse-battery")).status_code == 429


def test_token_expiry_and_tamper():
    assert dashboard.valid_token(dashboard.make_token())
    assert not dashboard.valid_token(dashboard.make_token(now=0))                 # long expired
    t = dashboard.make_token()
    assert not dashboard.valid_token(t[:-2] + "00")
    assert not dashboard.valid_token("9999999999.deadbeef")
    assert not dashboard.valid_token(None)


def test_cross_origin_post_blocked(authed):
    r = authed.post("/dashboard/approvals/1", headers={"origin": "https://evil.example",
                                                       "content-type": "application/x-www-form-urlencoded"},
                    content="decision=approve")
    assert r.status_code == 403


def test_webhooks_and_health_still_public_and_gated(client):
    assert client.get("/health").status_code == 200
    assert client.post("/webhooks/instantly", json={}).status_code == 401


# ---------- pages render ----------

def test_all_pages_render(authed):
    q, c, a = seed_pending()
    for p in ["", "approvals", "replies", "linkedin", "pipeline", "report", "health", f"account/{a}"]:
        r = authed.get(f"/dashboard/{p}")
        assert r.status_code == 200, p
        assert "ABM Denim" in r.text


def test_root_redirects_to_dashboard(client):
    assert client.get("/").headers["location"] == "/dashboard/"


def test_output_is_escaped(authed):
    evil = dict(CLEAN, body_1="<script>alert(1)</script> hi")
    q, _, _ = seed_pending(evil)
    html = authed.get(f"/dashboard/approvals?id={q}").text           # one-at-a-time view: open that one
    assert "<script>alert(1)</script>" not in html and "&lt;script&gt;" in html
    # flash message is escaped too
    assert "<img" not in authed.get("/dashboard/?msg=%3Cimg%20src=x%3E").text


# ---------- approvals ----------

def test_approve_clean_sequence(authed):
    q, _, _ = seed_pending()
    r = authed.post(f"/dashboard/approvals/{q}", **form(decision="approve", **CLEAN))
    assert r.status_code == 303 and "approved" in r.headers["location"]
    with get_session() as s:
        seq = s.get(Sequence, q)
        assert seq.state == "approved" and seq.final_steps["subject_1"] == CLEAN["subject_1"]
        assert seq.approved_at is not None


def test_edit_is_used_as_final_copy(authed):
    q, _, _ = seed_pending()
    edited = dict(CLEAN, body_3="Hi Sam, would a live video walk of our floor help?")
    authed.post(f"/dashboard/approvals/{q}", **form(decision="approve", **edited))
    with get_session() as s:
        assert s.get(Sequence, q).final_steps["body_3"] == edited["body_3"]


@pytest.mark.parametrize("bad", ["Our jeans are $18 each.", "We guarantee the shade.", "Only 3 spots left, act now!"])
def test_guardrail_blocks_bad_edit(authed, bad):
    q, _, _ = seed_pending()
    r = authed.post(f"/dashboard/approvals/{q}", **form(decision="approve", **dict(CLEAN, body_2=bad)))
    assert r.status_code == 303 and "blocked" in r.headers["location"]
    with get_session() as s:
        seq = s.get(Sequence, q)
        assert seq.state == "pending" and seq.final_steps is None


def test_reject_and_no_double_decision(authed):
    q, _, _ = seed_pending()
    authed.post(f"/dashboard/approvals/{q}", **form(decision="reject", **CLEAN))
    with get_session() as s:
        assert s.get(Sequence, q).state == "rejected"
    r = authed.post(f"/dashboard/approvals/{q}", **form(decision="approve", **CLEAN))
    assert "already" in r.headers["location"]
    with get_session() as s:
        assert s.get(Sequence, q).state == "rejected"


def test_unknown_decision_and_missing_sequence(authed):
    q, _, _ = seed_pending()
    assert "blocked" in authed.post(f"/dashboard/approvals/{q}", **form(decision="maybe", **CLEAN)).headers["location"]
    assert "not+found" in authed.post("/dashboard/approvals/999999", **form(decision="approve")).headers["location"].replace("%20", "+")


# ---------- replies / linkedin ----------

def test_mark_reply_handled(authed):
    _, c, _ = seed_pending()
    with get_session() as s:
        r = Reply(event_id=f"e{_n[0]}", contact_id=c, email="sam@x.com", kind="reply", text="Interested!",
                  category="interested", summary="wants a call", suggested_reply="Great, book here",
                  state="processed")
        s.add(r)
        s.flush()
        rid = r.id
    assert "wants a call" in authed.get("/dashboard/replies").text
    authed.post(f"/dashboard/replies/{rid}/handled")
    with get_session() as s:
        assert s.get(Reply, rid).state == "handled"
    assert "wants a call" not in authed.get("/dashboard/replies").text


def test_linkedin_done_and_skip(authed):
    _, c, _ = seed_pending()
    with get_session() as s:
        t1 = LinkedInTask(contact_id=c, kind="connect", due_date=datetime.utcnow() - timedelta(hours=1), text="hello one")
        t2 = LinkedInTask(contact_id=c, kind="dm", due_date=datetime.utcnow() - timedelta(hours=1), text="hello two")
        future = LinkedInTask(contact_id=c, kind="dm", due_date=datetime.utcnow() + timedelta(days=5), text="not yet")
        s.add_all([t1, t2, future])
        s.flush()
        i1, i2, i3 = t1.id, t2.id, future.id
    html = authed.get("/dashboard/linkedin").text
    assert "hello one" in html and "hello two" in html and "not yet" not in html
    authed.post(f"/dashboard/linkedin/{i1}", **form(mark="done"))
    authed.post(f"/dashboard/linkedin/{i2}", **form(mark="skipped"))
    assert "Unknown" in authed.post(f"/dashboard/linkedin/{i3}", **form(mark="hack")).headers["location"].replace("+", " ")
    with get_session() as s:
        assert s.get(LinkedInTask, i1).status == "done"
        assert s.get(LinkedInTask, i2).status == "skipped"
        assert s.get(LinkedInTask, i3).status == "pending"


# ---------- sheets are optional now ----------

def test_sheet_agents_are_noops_without_sheet():
    config._cfg = None
    assert a6.run()["skipped"].startswith("no sheet")
    assert a7.linkedin_queue()["skipped"].startswith("no sheet")


def test_health_page_shows_no_secrets(authed, monkeypatch):
    monkeypatch.setenv("INSTANTLY_WEBHOOK_SECRET", "super-secret-value-123")
    config._cfg = None
    html = authed.get("/dashboard/health").text
    assert "super-secret-value-123" not in html and "correct-horse-battery" not in html
