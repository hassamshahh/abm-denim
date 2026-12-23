"""Audit fixes (2026-12-22) + the self-healing layer. Named zz_ so it runs last on the shared DB."""
import os
import sys
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")
os.environ.setdefault("SENDER_NAME", "Test Sender")
os.environ["SENDER_POSTAL_ADDRESS"] = "1 Test St, Karachi"
os.environ["DISABLE_SCHEDULER"] = "true"
os.environ["DASHBOARD_PASSWORD"] = "correct-horse-battery"

import pytest                                                         # noqa: E402

import config                                                         # noqa: E402
import selfheal                                                       # noqa: E402
from agents import agent_01_sourcer as a1                             # noqa: E402
from agents import agent_02_pain as a2                                # noqa: E402
from agents import agent_04_enricher as e4                            # noqa: E402
from agents import agent_07_sender as s7                              # noqa: E402
from agents import agent_08_replies as r8                             # noqa: E402
from agents import agent_10_healer as h10                             # noqa: E402
from agents import common                                             # noqa: E402
from db import (KV, Account, AgentRun, Contact, Incident, Reply, Sequence,  # noqa: E402
                Suppression, create_all_tables, get_session, kv_get, kv_set)
from guardrails import lint_text                                      # noqa: E402
from integrations import apollo_people, instantly, verifier           # noqa: E402
from integrations.verifier import VerifyResult                        # noqa: E402

config._cfg = None
create_all_tables()

GOOD = {
    "subject_1": "order ten, not order one",
    "body_1": "Hi Sam, most factories are fine on the first order. The test is the tenth. ABM Denim "
              "has been making men's jeans for over 30 years and now builds own-label lines for US brands "
              "from 2,000 pieces across up to 5 washes. Reply with your volume per run, your deadline "
              "and who makes your jeans now.\n\nTest Sender",
    "body_2": "We don't promise an identical shade between dye lots. Nobody honest can. We show you the "
              "real range of each wash before bulk and sort every carton by shade lot.\n\nTest Sender",
    "body_3": "Want a live video walk of our floor before anything else?\n\nTest Sender",
    "body_4": "Last note from me. If sourcing sits with someone else, who should I talk to?\n\nTest Sender",
    "li_connect": "Hi Sam, I work with US denim brands on production. Would be good to connect.",
    "li_dm": "A Program File keeps your approved pattern, spec and wash recipe on file, so a reorder "
             "starts from the file and not from a new sample.",
}
_n = [0]


@pytest.fixture(autouse=True)
def alerts(monkeypatch):
    sent: list[str] = []
    monkeypatch.setattr(selfheal, "alert", lambda m: sent.append(m) or True)
    monkeypatch.setattr(r8, "alert", lambda m: sent.append(m) or True)
    yield sent
    for name in list(selfheal.all_pauses()):
        selfheal.resume(name)


def _cfg(**env):
    for k, v in env.items():
        os.environ[k] = v
    config._cfg = None


def _account(status="enriched", source="google", created=None, **kw) -> int:
    _n[0] += 1
    with get_session() as s:
        a = Account(domain=kw.pop("domain", f"sh{_n[0]}.com"), name=f"SH{_n[0]}", source=source, status=status,
                    score=kw.pop("score", 70), sources_seen=[], import_origins=[], burned_signals=[],
                    disqualifiers=[], **kw)
        if created:
            a.created_at = created
        s.add(a)
        s.flush()
        return a.id


def _contact(aid: int, local: str) -> tuple[int, str]:
    with get_session() as s:
        dom = s.get(Account, aid).domain
        c = Contact(account_id=aid, name=f"{local.title()} Lee", title="Founder", persona="founder",
                    email=f"{local}@{dom}", verify_status="valid", verified_at=datetime.utcnow())
        s.add(c)
        s.flush()
        return c.id, c.email


def _approved(cid: int) -> int:
    with get_session() as s:
        q = Sequence(contact_id=cid, angle="default", steps=dict(GOOD), final_steps=dict(GOOD),
                     state="approved", approved_at=datetime.utcnow())
        s.add(q)
        s.flush()
        return q.id


def _park_queue():
    with get_session() as s:
        for q in s.query(Sequence).filter(Sequence.state == "approved"):
            q.state = "parked"


def _state(seq_id: int) -> str:
    with get_session() as s:
        return s.get(Sequence, seq_id).state


# ---------- HIGH: a reply from one person stops outreach to the whole company ----------

def _reply(email: str, category: str):
    r8.ingest_instantly({"event_id": f"ev-{email}-{category}", "kind": "reply", "email": email, "text": "Thanks."})
    r8.process(classify=lambda t: {"category": category, "summary": category, "confidence": 1.0},
               writer=lambda p: "Thanks, happy to talk. Test Sender")


@pytest.mark.parametrize("category", ["not_interested", "interested", "not_now"])
def test_reply_at_company_blocks_colleagues(category):
    _park_queue()
    _cfg(EMAIL_AUTO_SEND="true", DAILY_LAUNCH_CAP="100000", ACCOUNT_CONTACT_GAP_DAYS="7")
    aid = _account()
    sam, sam_email = _contact(aid, "sam")
    kim, kim_email = _contact(aid, "kim")
    q_sam = _approved(sam)
    stats = s7.launch(adder=lambda *a: None)
    assert _state(q_sam) == "launched", repr(stats)[:400]
    _reply(sam_email, category)
    q_kim = _approved(kim)
    with get_session() as s:                       # well past the 7-day gap
        s.get(Sequence, q_sam).launched_at = datetime.utcnow() - timedelta(days=9)
    sent = []
    s7.launch(adder=lambda email, *a: sent.append(email))
    assert kim_email not in sent
    assert _state(q_kim) in ("held", "approved")
    if category == "not_interested":
        with get_session() as s:
            dom = s.get(Account, aid).domain
            assert s.query(Suppression).filter_by(value=dom).first() is not None
    _cfg(EMAIL_AUTO_SEND="false", DAILY_LAUNCH_CAP="15")


def test_bounce_does_not_hold_colleagues():
    _park_queue()
    _cfg(EMAIL_AUTO_SEND="true", DAILY_LAUNCH_CAP="100000", ACCOUNT_CONTACT_GAP_DAYS="0")
    aid = _account()
    sam, sam_email = _contact(aid, "sam")
    kim, kim_email = _contact(aid, "kim")
    _approved(sam)
    s7.launch(adder=lambda *a: None)
    r8.ingest_instantly({"event_id": "bounce-x" + sam_email, "kind": "bounce", "email": sam_email, "text": ""})
    q_kim = _approved(kim)
    s7.launch(adder=lambda *a: None)
    assert _state(q_kim) == "launched"
    _cfg(EMAIL_AUTO_SEND="false", DAILY_LAUNCH_CAP="15", ACCOUNT_CONTACT_GAP_DAYS="7")


# ---------- MEDIUM: guardrail gaps found in the audit ----------

@pytest.mark.parametrize("text", [
    "We can start with a 500-piece run", "Minimum is 1,000 pair", "orders of 800 jeans",
    "Our denim costs about 30% less than China", "Reply by Friday, we only take three brands this quarter",
    "making jeans since 1994", "We don't talk tariffs, and we will match your exact shade",
    "We have three decades on the floor",
])
def test_audit_phrases_blocked_in_cold_email(text):
    assert lint_text(text, scarcity_enabled=False), text


@pytest.mark.parametrize("text", [
    "roughly 8 dollars a pair", "20 percent below what Chinese factories charge", "Samples are on us",
    "We send complimentary samples",
])
def test_audit_phrases_blocked_in_replies(text):
    assert lint_text(text, reply_mode=True), text


@pytest.mark.parametrize("text", [
    "We don't promise an identical shade between dye lots. Nobody honest can.",
    "Reply with your volume per run, your deadline and who makes your jeans now.",
    "Own-label denim from 2,000 pieces in total, split across up to 5 washes.",
    "We have been making jeans for over 30 years.", "We do not and will never promise an exact shade.",
    "Count on us to reply within one business day.",
])
def test_allowed_phrases_still_pass(text):
    assert lint_text(text) == [] and lint_text(text, reply_mode=True) == []


def test_footer_not_double_signed():
    _cfg(SENDER_NAME="Ayra")
    f = instantly.build_footer()
    assert "Ayra" not in f and "ABM Denim" in f and "1 Test St" in f
    _cfg(SENDER_NAME="Test Sender")


# ---------- incident log + escalation policy ----------

def test_incident_dedup_and_escalation(alerts):
    selfheal.record("source_failed", "zz-src", detail="boom 1")
    assert alerts == []                               # escalate_after = 2
    selfheal.record("source_failed", "zz-src", detail="boom 2")
    assert len(alerts) == 1 and "seen 2x" in alerts[0]
    selfheal.record("source_failed", "zz-src", detail="boom 3")
    assert len(alerts) == 1                           # no repeat inside 12h
    with get_session() as s:
        inc = s.query(Incident).filter_by(kind="source_failed", subject="zz-src").one()
        assert inc.count == 3 and inc.status == "auto_fixed" and "boom 3" in inc.detail
    selfheal.record("source_failed", "zz-src", now=datetime.utcnow() + timedelta(hours=13))
    assert len(alerts) == 2                           # re-escalates after the window

    for _ in range(5):
        selfheal.record("account_parked", "zz-quiet.com")
    assert len(alerts) == 2                           # info: logged, never escalated


def test_resolution_note_is_quoted_next_time(alerts):
    iid = selfheal.record("webhook_silence", "zz-1", detail="no events")
    assert len(alerts) == 1 and "CRITICAL" in alerts[0]
    assert selfheal.resolve_id(iid, "re-saved the webhook secret in Instantly")
    selfheal.record("webhook_silence", "zz-2", detail="no events again")
    assert "Last time this was fixed by: re-saved the webhook secret" in alerts[-1]


def test_record_never_raises(monkeypatch):
    with monkeypatch.context() as m:
        m.setattr(selfheal, "get_session", lambda: (_ for _ in ()).throw(RuntimeError("db down")))
        assert selfheal.record("agent_failed", "x") is None


# ---------- circuit breaker + pause switches in tracked() ----------

def test_circuit_breaker_pauses_paid_agent(monkeypatch, alerts):
    monkeypatch.setattr(common, "COSTLY", {"zz_paid"})
    calls = [0]

    @common.tracked("zz_paid")
    def flaky(fail=True):
        calls[0] += 1
        if fail:
            raise RuntimeError("Apify 402: out of money")
        return {"done": 1}

    for _ in range(6):
        flaky()
    assert calls[0] == 5                                   # 6th run skipped: paused
    assert "circuit breaker" in (selfheal.paused("agent:zz_paid") or "")
    assert any("Agent paused" in a for a in alerts)
    selfheal.resume("agent:zz_paid")
    assert flaky(fail=False) == {"done": 1}
    with get_session() as s:
        assert s.query(Incident).filter_by(kind="agent_failed", subject="zz_paid").one().status == "resolved"


def test_same_agent_never_runs_twice_at_once():
    inner = []

    @common.tracked("zz_reentrant")
    def outer():
        inner.append(outer())                              # re-entry while running
        return {"ok": 1}

    assert outer() == {"ok": 1} and inner == [{"skipped": "already running"}]


# ---------- pain agent: retry cap + daily spend cap ----------

def test_failing_account_is_parked_after_three_tries(monkeypatch):
    aid = _account(status="new", created=datetime(2000, 1, 1))     # oldest: picked first
    monkeypatch.setattr(a2, "_gather_text", lambda acc: (_ for _ in ()).throw(RuntimeError("crawl timeout")))
    for day in range(3):
        a2.run(limit=1, now=datetime(2030, 1, 1 + day))
    with get_session() as s:
        a = s.get(Account, aid)
        assert a.status == "rejected" and "analysis_failed" in a.disqualifiers and a.pain_attempts == 3
        assert s.query(Incident).filter_by(kind="account_parked", subject=a.domain).count() == 1


def test_daily_analysis_cap(monkeypatch):
    _account(status="new")
    monkeypatch.setattr(a2, "_gather_text", lambda acc: pytest.fail("must not crawl past the cap"))
    _cfg(PAIN_DAILY_CAP="0")
    stats = a2.run(now=datetime(2030, 2, 1))
    assert "capped" in stats
    _cfg(PAIN_DAILY_CAP="60")


# ---------- enricher: no lost paid contacts, credits stop the run, verifier outages retry ----------

def _people(dom):
    return [{"apollo_id": f"{dom}-p{i}", "name": f"P{i} X", "title": "Founder", "persona": "founder",
             "linkedin_url": None} for i in (1, 2)]


def test_reveal_failure_keeps_account_and_person_for_retry(monkeypatch):
    aid = _account(status="qualified", score=99)
    with get_session() as s:
        dom = s.get(Account, aid).domain
    monkeypatch.setattr(e4.apollo_people, "find_people", lambda d, limit=None: _people(dom) if d == dom else [])
    monkeypatch.setattr(e4, "verify_email", lambda e: VerifyResult("valid", "millionverifier"))
    reveals = []

    def reveal(pid):
        reveals.append(pid)
        if pid.endswith("p2") and len(reveals) <= 2:
            raise apollo_people.ApolloError("/people/match 500: upstream hiccup")
        return f"{pid}@{dom}", "verified"
    monkeypatch.setattr(e4.apollo_people, "reveal_email", reveal)
    e4.run(limit=50)
    with get_session() as s:
        a = s.get(Account, aid)
        assert a.status == "qualified" and a.enrich_attempts == 1
        assert [c.apollo_id for c in a.contacts] == [f"{dom}-p1"]      # p2 not saved without an email
    e4.run(limit=50)
    with get_session() as s:
        a = s.get(Account, aid)
        assert a.status == "enriched" and len(a.contacts) == 2
    assert reveals.count(f"{dom}-p1") == 1                             # never bought twice


def test_apollo_out_of_credits_stops_run_and_escalates(monkeypatch, alerts):
    aid = _account(status="qualified", score=98)
    with get_session() as s:
        dom = s.get(Account, aid).domain
    monkeypatch.setattr(e4.apollo_people, "find_people", lambda d, limit=None: _people(dom) if d == dom else [])
    monkeypatch.setattr(e4.apollo_people, "reveal_email", lambda pid: (_ for _ in ()).throw(
        apollo_people.ApolloError("/people/match 422: Insufficient credits")))
    e4.run(limit=50)
    with get_session() as s:
        assert s.get(Account, aid).status == "qualified"
        assert s.get(Account, aid).enrich_attempts in (0, None)         # not the account's fault
    assert any("out of credits" in a for a in alerts)


def test_verifier_outage_leaves_email_unverified_then_retries(monkeypatch):
    aid = _account(status="qualified", score=97)
    with get_session() as s:
        dom = s.get(Account, aid).domain
    monkeypatch.setattr(e4.apollo_people, "find_people", lambda d, limit=None: _people(dom)[:1] if d == dom else [])
    monkeypatch.setattr(e4.apollo_people, "reveal_email", lambda pid: (f"{pid}@{dom}", "verified"))
    monkeypatch.setattr(e4, "verify_email", lambda e: VerifyResult("unknown", "reoon", error=True))
    e4.run(limit=50)
    with get_session() as s:
        c = s.query(Contact).filter_by(apollo_id=f"{dom}-p1").one()
        assert c.verified_at is None and c.verify_attempts == 1
    monkeypatch.setattr(e4, "verify_email", lambda e: VerifyResult("valid", "millionverifier"))
    e4.run(limit=50)
    with get_session() as s:
        c = s.query(Contact).filter_by(apollo_id=f"{dom}-p1").one()
        assert c.verify_status == "valid" and c.verified_at is not None


def test_verifier_reports_errors(monkeypatch):
    _cfg(MILLIONVERIFIER_API_KEY="", REOON_API_KEY="")
    assert verifier.verify_email("a@b.com").error
    _cfg(MILLIONVERIFIER_API_KEY="k", REOON_API_KEY="k")
    monkeypatch.setattr(verifier, "_mv", lambda e, k: (_ for _ in ()).throw(RuntimeError("402")))
    monkeypatch.setattr(verifier, "_reoon", lambda e, k: (_ for _ in ()).throw(RuntimeError("timeout")))
    assert verifier.verify_email("a@b.com").error
    monkeypatch.setattr(verifier, "_mv", lambda e, k: "ok")
    r = verifier.verify_email("a@b.com")
    assert r.status == "valid" and not r.error
    _cfg(MILLIONVERIFIER_API_KEY="", REOON_API_KEY="")


# ---------- sourcer: sources are independent; Apollo cursor ----------

def test_one_failing_source_does_not_stop_the_others(monkeypatch):
    _cfg(APOLLO_API_KEY="k", APIFY_ACTOR_GOOGLE_SERP="apify/google-search-scraper")
    monkeypatch.setattr(a1.apify, "google_search", lambda q: (_ for _ in ()).throw(RuntimeError("Apify down")))
    monkeypatch.setattr(a1.apollo_companies, "search",
                        lambda kw, page: ([{"domain": "zz-newbrand.com", "name": "N", "source": "apollo"}], 1))
    stats = a1.run()
    assert stats["apollo"] == 1 and str(stats["google"]).startswith("failed")
    with get_session() as s:
        assert s.query(Account).filter_by(domain="zz-newbrand.com").count() == 1
    _cfg(APOLLO_API_KEY="")


def test_all_sources_failing_fails_the_run(monkeypatch):
    _cfg(APOLLO_API_KEY="", APIFY_ACTOR_GOOGLE_SERP="apify/google-search-scraper")
    monkeypatch.setattr(a1.apify, "google_search", lambda q: (_ for _ in ()).throw(RuntimeError("Apify down")))
    assert a1.run() == {}
    with get_session() as s:
        assert s.query(AgentRun).filter_by(agent="01_sourcer").order_by(AgentRun.id.desc()).first().ok is False


def test_paused_source_is_skipped(monkeypatch):
    _cfg(APOLLO_API_KEY="", APIFY_ACTOR_GOOGLE_SERP="apify/google-search-scraper")
    selfheal.pause("source:google", "test")
    monkeypatch.setattr(a1.apify, "google_search", lambda q: pytest.fail("paused source ran"))
    assert a1.run()["google"] == "paused"


def test_noise_only_page_does_not_skip_remaining_pages(monkeypatch):
    with get_session() as s:
        kv_set(s, "apollo_src_query", "0")
        kv_set(s, "apollo_src_page", "1")
    monkeypatch.setattr(a1.apollo_companies, "search", lambda kw, page: ([], 3))   # all filtered as noise
    a1._apollo_rows({})
    with get_session() as s:
        assert kv_get(s, "apollo_src_query") == "0" and kv_get(s, "apollo_src_page") == "2"


# ---------- healer ----------

def test_bounce_brake_pauses_launches(alerts):
    _park_queue()
    now = datetime.utcnow()
    with get_session() as s:
        for i in range(5):
            s.add(Reply(event_id=f"zz-bounce-{i}", email=f"b{i}@x.com", kind="bounce", received_at=now,
                        state="processed", category="bounce"))
    assert h10.check_bounces(now).startswith("PAUSED")
    assert "bounce brake" in selfheal.paused("launch")
    assert any("Bounce brake" in a for a in alerts)
    _cfg(EMAIL_AUTO_SEND="true")
    aid = _account()
    cid, _ = _contact(aid, "pat")
    q = _approved(cid)
    stats = s7.launch(adder=lambda *a: pytest.fail("launched while paused"))
    assert "paused" in stats and _state(q) == "approved"
    h10.check_bounces(now)                          # never resumes on its own
    assert selfheal.paused("launch")
    _cfg(EMAIL_AUTO_SEND="false")
    with get_session() as s:
        s.query(Reply).filter(Reply.event_id.like("zz-bounce-%")).delete(synchronize_session=False)
        s.get(Sequence, q).state = "parked"


def test_healer_reruns_free_agents_and_catches_up_sourcing_once(monkeypatch):
    calls = []
    monkeypatch.setattr(h10.agent_09_report, "stale_agents",
                        lambda now=None: {"03_scorer": "late", "01_sourcer": "late", "02_pain": "late"})
    now = datetime(2031, 3, 1, 12)
    h10.check_agents(now, rerun=lambda name: calls.append(name) or {})
    h10.check_agents(now + timedelta(hours=1), rerun=lambda name: calls.append(name) or {})
    assert calls.count("scorer") == 2 and calls.count("sourcer") == 1 and "pain" not in calls
    with get_session() as s:
        assert s.query(Incident).filter_by(kind="agent_stale", subject="02_pain").one().count == 2


def test_yield_check_escalates_zero_and_pauses_google(alerts):
    start = datetime(2032, 1, 1)
    for i in range(30):
        _account(status="rejected", source="google", score=40, created=start)
    now = start + timedelta(days=5)
    h10.check_yield(now)
    assert any("Scoring is rejecting every account" in a for a in alerts)
    assert not selfheal.paused("source:google")          # no other source qualifies: don't pause
    for i in range(10):
        _account(status="rejected", source="google", score=40, created=start)
    _account(status="qualified", source="apollo", score=80, created=start)
    h10.check_yield(now)
    assert selfheal.paused("source:google")
    with get_session() as s:
        assert s.query(Incident).filter_by(kind="scoring_zero").one().status == "resolved"


def test_healer_survives_a_crashing_check(monkeypatch):
    monkeypatch.setattr(h10, "CHECKS", [lambda now: 1 / 0, h10.check_launches])
    stats = h10.run()
    assert any(str(v).startswith("error: ZeroDivisionError") for v in stats.values())


# ---------- dashboard + webhook hardening ----------

@pytest.fixture
def authed():
    from fastapi.testclient import TestClient

    import dashboard
    from server import app
    _cfg(DASHBOARD_PASSWORD="correct-horse-battery")
    dashboard._fails.clear()
    c = TestClient(app, follow_redirects=False)
    c.post("/dashboard/login", content="password=correct-horse-battery",
           headers={"content-type": "application/x-www-form-urlencoded"})
    return c


def test_healing_page_resolve_and_resume(authed):
    selfheal.pause("launch", "bounce brake: test")
    iid = selfheal.record("bounce_brake", "launches", detail="7-day bounce rate 5%")
    html = authed.get("/dashboard/healing").text
    assert "Bounce brake" in html and "Resume" in html and "7-day bounce rate 5%" in html
    form = {"content-type": "application/x-www-form-urlencoded"}
    r = authed.post(f"/dashboard/healing/{iid}/resolve", content="note=removed+bad+domain", headers=form)
    assert r.status_code == 303
    r = authed.post("/dashboard/healing/resume", content="name=launch", headers=form)
    assert r.status_code == 303 and not selfheal.paused("launch")
    with get_session() as s:
        assert s.get(Incident, iid).resolution == "removed bad domain"


def test_login_rejects_cross_site_origin(authed):
    r = authed.post("/dashboard/login", content="password=x",
                    headers={"content-type": "application/x-www-form-urlencoded", "origin": "https://evil.example"})
    assert r.status_code == 403


def test_hand_written_sequence_can_be_approved(authed):
    aid = _account()
    cid, _ = _contact(aid, "hand")
    with get_session() as s:
        q = Sequence(contact_id=cid, angle="default", steps={k: "" for k in GOOD}, state="lint_failed",
                     lint_issues=["no usable draft after 3 tries: write it by hand"])
        s.add(q)
        s.flush()
        qid = q.id
    assert "Write by hand" in authed.get("/dashboard/approvals").text
    from urllib.parse import urlencode
    authed.post(f"/dashboard/approvals/{qid}", content=urlencode({**GOOD, "decision": "approve"}),
                headers={"content-type": "application/x-www-form-urlencoded"})
    assert _state(qid) == "approved"
    with get_session() as s:
        s.get(Sequence, qid).state = "parked"


def test_instantly_webhook_list_payload_is_ignored(authed):
    old = os.environ.get("INSTANTLY_WEBHOOK_SECRET", "")
    _cfg(INSTANTLY_WEBHOOK_SECRET="s" * 40)
    r = authed.post("/webhooks/instantly", json=[{"event_type": "reply_received"}],
                    headers={"x-webhook-secret": "s" * 40})
    _cfg(INSTANTLY_WEBHOOK_SECRET=old)
    assert r.status_code == 200 and r.json() == {"status": "ignored"}


def test_cron_jobs_use_the_configured_timezone():
    from apscheduler.schedulers.background import BackgroundScheduler

    import main
    sched = BackgroundScheduler(timezone="America/New_York")
    main.build_jobs(sched)
    jobs = {j.id: j for j in sched.get_jobs()}
    assert len(jobs) == 13 and "healer" in jobs and "backup" in jobs
    assert all(str(j.trigger.timezone) == "America/New_York" for j in jobs.values())
    assert all(j.misfire_grace_time == 1800 and j.coalesce for j in jobs.values())


# ---------- backups + new dashboard views ----------

def test_backup_roundtrip(tmp_path, monkeypatch):
    import backup
    monkeypatch.setenv("BACKUP_DIR", str(tmp_path))
    aid = _account(domain="zz-backup-brand.com")
    out = backup.write_backup()
    assert out["rows"] > 0 and (tmp_path / out["file"]).exists()
    snap = backup.load((tmp_path / out["file"]).read_bytes())
    assert any(r["domain"] == "zz-backup-brand.com" for r in snap["tables"]["accounts"])
    with pytest.raises(RuntimeError):
        backup.restore(snap)                              # refuses a non-empty database
    for i in range(16):                                    # keeps only the newest BACKUP_KEEP
        backup.write_backup(now=datetime(2030, 1, 1, 0, i))
    assert len(backup.list_backups()) == 14


def test_backup_restores_into_empty_database(tmp_path):
    import subprocess
    import backup
    raw = backup.to_bytes(backup.snapshot())
    f = tmp_path / "b.json.gz"
    f.write_bytes(raw)
    target = tmp_path / "restored.db"
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    r = subprocess.run([sys.executable, os.path.join(root, "scripts", "restore_backup.py"), "--file", str(f),
                        "--database-url", f"sqlite:///{target}"], capture_output=True, text=True, cwd=root)
    assert r.returncode == 0, r.stderr[-800:]
    import sqlite3
    n = sqlite3.connect(target).execute("select count(*) from accounts").fetchone()[0]
    assert n == len(backup.load(raw)["tables"]["accounts"]) and n > 0


def test_backup_download_requires_login_and_works(authed):
    from fastapi.testclient import TestClient

    from server import app
    assert TestClient(app, follow_redirects=False).get("/dashboard/backup/now").status_code == 303
    r = authed.get("/dashboard/backup/now")
    assert r.status_code == 200 and r.headers["content-type"] == "application/gzip"
    assert authed.get("/dashboard/backup/file/..%2F.env").status_code in (303, 404)


def test_focus_view_next_save_and_keep_edits(authed):
    _park_queue()
    with get_session() as s:
        for q in s.query(Sequence).filter(Sequence.state == "pending"):
            q.state = "parked"
    ids = []
    for name in ("one", "two"):
        aid = _account()
        cid, _ = _contact(aid, name)
        with get_session() as s:
            q = Sequence(contact_id=cid, angle="default", steps=dict(GOOD), state="pending")
            s.add(q)
            s.flush()
            ids.append(q.id)
    html = authed.get("/dashboard/approvals").text
    assert "1 of 2" in html and f'name=next value="{ids[1]}"' in html and "btn-approve" in html
    from urllib.parse import urlencode
    hdr = {"content-type": "application/x-www-form-urlencoded"}
    r = authed.post(f"/dashboard/approvals/{ids[0]}", content=urlencode({**GOOD, "decision": "approve",
                                                                          "next": ids[1]}), headers=hdr)
    assert f"id={ids[1]}" in r.headers["location"] and "approved" in r.headers["location"]
    bad = dict(GOOD, body_1="We guarantee it.")
    r = authed.post(f"/dashboard/approvals/{ids[1]}", content=urlencode({**bad, "decision": "approve"}), headers=hdr)
    assert f"id={ids[1]}" in r.headers["location"] and "blocked" in r.headers["location"]
    with get_session() as s:
        assert s.get(Sequence, ids[1]).steps["body_1"] == "We guarantee it."     # edit kept, not lost
        assert s.get(Sequence, ids[1]).state == "pending"
    authed.post(f"/dashboard/approvals/{ids[1]}", content=urlencode({**GOOD, "decision": "save"}), headers=hdr)
    with get_session() as s:
        assert s.get(Sequence, ids[1]).steps["body_1"] == GOOD["body_1"] and s.get(Sequence, ids[1]).state == "pending"
        s.get(Sequence, ids[0]).state = "parked"
        s.get(Sequence, ids[1]).state = "parked"


def test_mobile_shell_and_more_page(authed):
    html = authed.get("/dashboard/").text
    assert "class=tabs" in html and "viewport-fit=cover" in html and "Funnel" in html
    assert authed.get("/dashboard/more").status_code == 200
    assert authed.get("/dashboard/pipeline?q=zz").status_code == 200
