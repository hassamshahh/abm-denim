import hashlib
import hmac
import json
import os
import sys
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
os.environ["DATABASE_URL"] = "sqlite:///:memory:"
os.environ["SENDER_NAME"] = "Test Sender"
os.environ["DISABLE_SCHEDULER"] = "true"
os.environ["INSTANTLY_WEBHOOK_SECRET"] = "isecret"
os.environ["CALCOM_WEBHOOK_SECRET"] = "csecret"
os.environ["CALCOM_BOOKING_LINK"] = "https://cal.com/abm/intro"
os.environ.pop("ABM_SHEET_ID", None)

import pytest                                                         # noqa: E402
from fastapi.testclient import TestClient                             # noqa: E402

import config                                                         # noqa: E402
from agents import agent_08_replies as a8                             # noqa: E402
from agents import agent_09_report as a9                              # noqa: E402
from db import (Account, AgentRun, Booking, Contact, Reply, Sequence, Suppression,  # noqa: E402
                create_all_tables, get_session, is_sendable)
from guardrails import lint_text                                      # noqa: E402
from integrations import webhooks as wh                               # noqa: E402

config._cfg = None
create_all_tables()
_n = [0]


def seed_contact(email=None, source="google", angle="shade", persona="founder", launched=True):
    _n[0] += 1
    dom = f"w3brand{_n[0]}.com"
    with get_session() as s:
        a = Account(domain=dom, name=f"Brand{_n[0]}", source=source, status="enriched", score=80,
                    sources_seen=[], import_origins=[], burned_signals=[], disqualifiers=[])
        s.add(a)
        s.flush()
        c = Contact(account_id=a.id, name="Sam Lee", title="Founder", persona=persona,
                    email=email or f"sam@{dom}", verify_status="valid", verified_at=datetime.utcnow())
        s.add(c)
        s.flush()
        q = Sequence(contact_id=c.id, angle=angle, steps={}, final_steps={}, state="launched" if launched else "approved",
                     launched_at=datetime.utcnow() if launched else None)
        s.add(q)
        s.flush()
        return c.id, c.email, dom


# ---------- webhook parsing + auth ----------

def test_secrets_fail_closed():
    assert not wh.secrets_match("", "anything")
    assert not wh.secrets_match("x", None)
    assert not wh.secrets_match("x", "y")
    assert wh.secrets_match("x", "x")


def test_calcom_signature():
    body = b'{"a":1}'
    sig = hmac.new(b"s", body, hashlib.sha256).hexdigest()
    assert wh.verify_calcom_signature(body, sig, "s")
    assert not wh.verify_calcom_signature(body, sig, "")           # secret unset -> reject
    assert not wh.verify_calcom_signature(body, None, "s")
    assert not wh.verify_calcom_signature(b"tampered", sig, "s")


def test_parse_instantly_variants():
    ev = wh.parse_instantly({"event_type": "reply_received", "lead_email": "A@B.com",
                             "reply_text": "Sounds good\n\nOn Mon, Jan 5, X wrote:\n> old"})
    assert ev["kind"] == "reply" and ev["email"] == "a@b.com" and ev["text"] == "Sounds good"
    ev = wh.parse_instantly({"event_type": "email_bounced", "lead_email": "a@b.com"})
    assert ev["kind"] == "bounce"
    ev = wh.parse_instantly({"event_type": "reply_received", "email": "a@b.com",
                             "reply_html": "<p>Hi <b>there</b></p><script>x()</script>"})
    assert ev["text"] == "Hi there"
    assert wh.parse_instantly({"event_type": "email_opened", "lead_email": "a@b.com"}) is None
    assert wh.parse_instantly({"event_type": "reply_received"}) is None


def test_parse_calcom():
    p = {"triggerEvent": "BOOKING_CREATED", "payload": {
        "uid": "u1", "startTime": "2027-01-05T15:00:00Z",
        "attendees": [{"name": "Sam", "email": "Sam@X.com"}]}}
    ev = wh.parse_calcom(p)
    assert ev["uid"] == "u1" and ev["email"] == "sam@x.com" and ev["status"] == "booked"
    assert ev["start"] == datetime(2027, 1, 5, 15, 0)
    p["triggerEvent"] = "BOOKING_CANCELLED"
    assert wh.parse_calcom(p)["status"] == "cancelled"
    assert wh.parse_calcom({"triggerEvent": "PING"}) is None


# ---------- classification ----------

def test_regex_fast_paths_skip_the_llm():
    def boom(_):
        raise AssertionError("LLM must not be called")
    assert a8.classify_text("Please remove me from your list", boom)["category"] == "unsubscribe"
    assert a8.classify_text("I am out of office until Monday", boom)["category"] == "ooo"


def test_classifier_validates_llm_output():
    assert a8.classify_text("hi", lambda p: '{"category":"interested","summary":"s","confidence":0.9}')["category"] == "interested"
    assert a8.classify_text("hi", lambda p: '{"category":"bogus"}') is None
    assert a8.classify_text("hi", lambda p: "no json") is None


# ---------- reply pipeline ----------

GOOD_DRAFT = "Thanks Sam. Please share volume per run and deadline, and we can do a short call.\n\nTest Sender"


def run_process(classify, writer=None):
    config._cfg = None
    return a8.process(classify=classify, writer=writer)


def test_bounce_closes_the_send_gate_immediately():
    cid, email, _ = seed_contact()
    assert a8.ingest_instantly({"event_id": "b1", "kind": "bounce", "email": email, "text": ""}) == "bounce"
    with get_session() as s:
        c = s.get(Contact, cid)
        assert c.verify_status == "invalid" and not is_sendable(c)
        assert s.query(Suppression).filter_by(value=email).count() == 1


def test_duplicate_events_are_ignored():
    _, email, _ = seed_contact()
    ev = {"event_id": "dup1", "kind": "reply", "email": email, "text": "hello"}
    assert a8.ingest_instantly(ev) == "stored"
    assert a8.ingest_instantly(ev) == "duplicate"


def test_interested_reply_gets_linted_draft_with_booking_link():
    _, email, _ = seed_contact()
    a8.ingest_instantly({"event_id": "i1", "kind": "reply", "email": email, "text": "Interested, tell me more"})
    stats = run_process(lambda t: {"category": "interested", "summary": "wants info", "confidence": 0.9},
                        writer=lambda p: GOOD_DRAFT)
    assert stats["hot"] >= 1
    with get_session() as s:
        r = s.query(Reply).filter_by(event_id="i1").one()
        assert r.state == "processed" and r.category == "interested"
        assert GOOD_DRAFT in r.suggested_reply and "https://cal.com/abm/intro" in r.suggested_reply


def test_price_question_draft_may_say_pricing_but_never_a_figure():
    assert lint_text("Pricing is agreed on a short call.", reply_mode=True) == []
    assert lint_text("Pricing is agreed on a short call.") != []             # cold-email mode still blocks
    assert any(i.startswith("price_figure") for i in lint_text("About $12 per piece", reply_mode=True))


def test_draft_with_a_figure_is_rejected_and_left_for_a_human():
    _, email, _ = seed_contact()
    a8.ingest_instantly({"event_id": "q1", "kind": "reply", "email": email, "text": "What is your price?"})
    run_process(lambda t: {"category": "quote_request", "summary": "asks price", "confidence": 0.9},
                writer=lambda p: "We can do $9 per piece.")
    with get_session() as s:
        r = s.query(Reply).filter_by(event_id="q1").one()
        assert r.suggested_reply == "" and r.draft_note.startswith("draft_failed")


def test_unsubscribe_and_not_interested_suppress_without_drafting():
    _, e1, _ = seed_contact()
    _, e2, _ = seed_contact()
    a8.ingest_instantly({"event_id": "u1", "kind": "reply", "email": e1, "text": "stop emailing me"})
    a8.ingest_instantly({"event_id": "n1", "kind": "reply", "email": e2, "text": "no thanks"})
    run_process(lambda t: a8.classify_text(t, lambda p: '{"category":"not_interested","summary":"no","confidence":1}'),
                writer=lambda p: (_ for _ in ()).throw(AssertionError("must not draft")))
    with get_session() as s:
        assert {x.value for x in s.query(Suppression)} >= {e1, e2}
        assert s.query(Reply).filter_by(event_id="u1").one().suggested_reply is None


def test_classification_failure_retries_then_escalates_to_human():
    _, email, _ = seed_contact()
    a8.ingest_instantly({"event_id": "f1", "kind": "reply", "email": email, "text": "???"})
    for _ in range(3):
        run_process(lambda t: None)
    with get_session() as s:
        r = s.query(Reply).filter_by(event_id="f1").one()
        assert r.state == "needs_human" and r.attempts == 3


# ---------- bookings ----------

def test_booking_matched_by_email_then_domain_and_idempotent():
    cid, email, dom = seed_contact()
    ev = {"uid": "bk1", "status": "booked", "email": email, "name": "Sam", "start": datetime(2027, 1, 5, 15)}
    assert a8.ingest_calcom(ev) == "created"
    assert a8.ingest_calcom(ev) == "updated"
    other = dict(ev, uid="bk2", email=f"assistant@{dom}")            # different mailbox, same company
    a8.ingest_calcom(other)
    stranger = dict(ev, uid="bk3", email="someone@gmail.com")
    a8.ingest_calcom(stranger)
    with get_session() as s:
        assert s.query(Booking).filter_by(uid="bk1").count() == 1
        assert s.query(Booking).filter_by(uid="bk2").one().contact_id == cid
        assert s.query(Booking).filter_by(uid="bk3").one().contact_id is None
    a8.ingest_calcom(dict(ev, status="cancelled"))
    with get_session() as s:
        assert s.query(Booking).filter_by(uid="bk1").one().status == "cancelled"


# ---------- HTTP endpoints ----------

@pytest.fixture
def client():
    config._cfg = None
    from server import app
    return TestClient(app)          # no `with`: lifespan (scheduler) is not started


def test_instantly_endpoint_auth(client):
    body = {"event_type": "email_bounced", "lead_email": "nobody@nowhere.test"}
    assert client.post("/webhooks/instantly", json=body).status_code == 401
    assert client.post("/webhooks/instantly", json=body, headers={"X-Webhook-Secret": "wrong"}).status_code == 401
    r = client.post("/webhooks/instantly", json=body, headers={"X-Webhook-Secret": "isecret"})
    assert r.status_code == 200 and r.json()["status"] == "bounce"
    assert client.post("/webhooks/instantly?token=isecret",
                       json={"event_type": "email_opened", "lead_email": "a@b.com"}).json()["status"] == "ignored"


def test_calcom_endpoint_auth_and_booking(client):
    raw = json.dumps({"triggerEvent": "BOOKING_CREATED", "payload": {
        "uid": "http1", "startTime": "2027-02-01T10:00:00Z",
        "attendees": [{"name": "Pat", "email": "pat@ext.test"}]}}).encode()
    sig = hmac.new(b"csecret", raw, hashlib.sha256).hexdigest()
    assert client.post("/webhooks/calcom", content=raw).status_code == 401
    assert client.post("/webhooks/calcom", content=raw, headers={"X-Cal-Signature-256": "bad"}).status_code == 401
    r = client.post("/webhooks/calcom", content=raw, headers={"X-Cal-Signature-256": sig})
    assert r.status_code == 200 and r.json()["status"] == "created"


def test_endpoints_reject_everything_when_secrets_unset(client, monkeypatch):
    monkeypatch.setenv("INSTANTLY_WEBHOOK_SECRET", "")
    monkeypatch.setenv("CALCOM_WEBHOOK_SECRET", "")
    config._cfg = None
    assert client.post("/webhooks/instantly", json={}, headers={"X-Webhook-Secret": ""}).status_code == 401
    raw = b"{}"
    assert client.post("/webhooks/calcom", content=raw,
                       headers={"X-Cal-Signature-256": hmac.new(b"", raw, hashlib.sha256).hexdigest()}).status_code == 401
    monkeypatch.setenv("INSTANTLY_WEBHOOK_SECRET", "isecret")
    monkeypatch.setenv("CALCOM_WEBHOOK_SECRET", "csecret")
    config._cfg = None


# ---------- report ----------

def test_metrics_cohorts_and_suggestions():
    now = datetime.utcnow()
    # 25 contacts on angle 'shade' with 3 positive replies and 1 booking; 20 on 'spec' with nothing
    shade = [seed_contact(angle="cohortA", source="imports") for _ in range(25)]
    spec = [seed_contact(angle="cohortB", source="google") for _ in range(20)]
    for i in range(3):
        a8.ingest_instantly({"event_id": f"m{i}", "kind": "reply", "email": shade[i][1], "text": "yes"})
    with get_session() as s:
        for r in s.query(Reply).filter(Reply.event_id.in_(["m0", "m1", "m2"])):
            r.category, r.state = "interested", "processed"
    a8.ingest_calcom({"uid": "mb1", "status": "booked", "email": shade[0][1], "name": "S", "start": None})

    m = a9.compute_metrics(now - timedelta(days=7), now + timedelta(minutes=1))
    assert m["cohorts"]["angle"]["cohortA"]["launched"] == 25
    assert m["cohorts"]["angle"]["cohortA"]["positive"] == 3 and m["cohorts"]["angle"]["cohortA"]["booked"] == 1
    tips = " ".join(a9.suggestions(m))
    assert "Pause angle 'cohortB'" in tips and "Do more of angle 'cohortA'" in tips
    assert m["positive"] >= 3 and m["bookings"] >= 1


def test_bounce_spike_triggers_stop_advice():
    m = {"bounce_rate_all_time": 4.0, "cohorts": {"angle": {}, "persona": {}, "source": {}}}
    assert a9.suggestions(m)[0].startswith("STOP")


def test_stale_agent_detection():
    now = datetime.utcnow()
    with get_session() as s:
        s.query(AgentRun).delete()
        s.add(AgentRun(agent="08_replies", ok=True, finished_at=now - timedelta(hours=5)))
        s.add(AgentRun(agent="06_approval", ok=True, finished_at=now - timedelta(minutes=5)))
    old_start = a9.STARTED_AT
    try:
        a9.STARTED_AT = now - timedelta(hours=48)          # process up for 2 days
        stale = a9.stale_agents(now)
        assert "08_replies" in stale and "06_approval" not in stale and "01_sourcer" in stale
        a9.STARTED_AT = now - timedelta(hours=1)           # just restarted: never-ran agents get their slot
        stale = a9.stale_agents(now)
        assert "08_replies" in stale and "01_sourcer" not in stale
    finally:
        a9.STARTED_AT = old_start
