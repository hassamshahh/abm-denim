import os
import sys
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
os.environ["DATABASE_URL"] = "sqlite:///:memory:"
os.environ["SENDER_NAME"] = "Test Sender"
os.environ["SENDER_POSTAL_ADDRESS"] = "1 Test St, Karachi"

import pytest                                                        # noqa: E402

import config                                                        # noqa: E402
from agents import agent_05_personalizer as p5                       # noqa: E402
from agents import agent_06_approval as a6                           # noqa: E402
from agents import agent_07_sender as s7                             # noqa: E402
from db import (Account, Contact, Sequence, Suppression, create_all_tables,  # noqa: E402
                get_session)
from guardrails import SEQUENCE_KEYS, lint_sequence, lint_text       # noqa: E402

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


def test_good_sequence_is_clean():
    assert lint_sequence(GOOD) == []


@pytest.mark.parametrize("text,code", [
    ("Our price is the lowest around", "price"),
    ("We are $4 cheaper per piece", "price"),
    ("This avoids the new tariffs", "tariff_duty"),
    ("Quality is guaranteed", "guarantee"),
    ("We will match the exact shade of your sample", "shade_promise"),
    ("Hurry, last chance to book", "pressure"),
    ("We are a family business", "family_angle"),
    ("Hi [First Name]", "placeholder"),
    ("We start 3 programs a quarter", "scarcity"),
    ("Free samples for everyone", "not_offered"),
    ("MOQ is just 500 pieces", "moq"),
    ("We have 15 years of experience", "credential"),
])
def test_guardrails_block(text, code):
    assert any(i.startswith(code) for i in lint_text(text, scarcity_enabled=False)), text


def test_anti_guarantee_shade_line_is_allowed():
    assert lint_text("We don't promise an identical shade between dye lots. Nobody honest can.") == []


def test_scarcity_allowed_only_when_enabled():
    assert lint_text("We start 3 programs a quarter", scarcity_enabled=True) == []


def test_sequence_structure_and_length():
    bad = dict(GOOD, body_1="word " * 200, subject_1="x" * 90)
    issues = " ".join(lint_sequence(bad))
    assert "body_1: longer" in issues and "subject_1: longer" in issues
    assert any("missing" in i for i in lint_sequence({k: v for k, v in GOOD.items() if k != "li_dm"}))


def test_angle_choice():
    assert p5.choose_angle([{"type": "review_shade"}, {"type": "stockout"}]) == "shade"
    assert p5.choose_angle([{"type": "stockout"}]) == "reorder"
    assert p5.choose_angle([]) == "default"


def test_parse_sequence_requires_all_keys():
    import json
    assert p5.parse_sequence("noise " + json.dumps(GOOD) + " noise") == GOOD
    assert p5.parse_sequence(json.dumps({"body_1": "x"})) is None
    assert p5.parse_sequence("not json") is None


def test_draft_retries_with_issues_then_passes():
    acc = Account(domain="x.com", name="X", source="google", burned_signals=[])
    c = Contact(name="Sam Lee", title="Founder", persona="founder")
    calls = []

    def writer(prompt):
        calls.append(prompt)
        return dict(GOOD, body_1="Quality is guaranteed.") if len(calls) == 1 else GOOD

    steps, issues, _ = p5.draft_sequence(acc, c, writer=writer)
    assert issues == [] and steps == GOOD and len(calls) == 2
    assert "guarantee" in calls[1]           # lint feedback was sent back to the writer


def test_draft_gives_up_after_two_failures():
    acc = Account(domain="x.com", name="X", source="google", burned_signals=[])
    c = Contact(name="Sam", persona="founder")
    steps, issues, _ = p5.draft_sequence(acc, c, writer=lambda _p: dict(GOOD, body_1="guaranteed"))
    assert issues


def test_approval_decisions():
    row = {k: GOOD[k] for k in SEQUENCE_KEYS}
    assert a6.decision_to_update("Approve", row)[0] == "approved"
    assert a6.decision_to_update("Reject", row)[0] == "rejected"
    edited = dict(row, body_1="We are cheaper per piece")       # human edit breaks a rule
    state, final, status = a6.decision_to_update("Approve", edited)
    assert state == "pending" and final is None and status.startswith("blocked")


# ---- sender: the gate, end to end on an in-memory DB ----

_n = [0]


def _seed(email_status="valid", age_days=1, suppressed=False, linkedin="https://linkedin.com/in/x",
          apollo=None, account_id=None):
    create_all_tables()
    _n[0] += 1
    dom = f"brand{_n[0]}.com"
    with get_session() as s:
        if account_id:
            a = s.get(Account, account_id)
            dom = a.domain
        else:
            a = Account(domain=dom, name="Brand", source="google",
                        status="enriched", score=80, sources_seen=[], import_origins=[],
                        burned_signals=[], disqualifiers=[])
            s.add(a)
            s.flush()
        c = Contact(account_id=a.id, name="Sam Lee", title="Founder", persona="founder",
                    email=f"sam{_n[0]}@{dom}", linkedin_url=linkedin, verify_status=email_status,
                    apollo_email_status=apollo,
                    verified_at=datetime.utcnow() - timedelta(days=age_days))
        s.add(c)
        s.flush()
        q = Sequence(contact_id=c.id, steps=GOOD, final_steps=GOOD, state="approved",
                     approved_at=datetime.utcnow())
        s.add(q)
        if suppressed:
            s.add(Suppression(value=dom, reason="test"))
        s.flush()
        return q.id


def _fresh_cfg(**env):
    for k, v in env.items():
        os.environ[k] = v
    config._cfg = None


def test_dry_run_sends_nothing():
    _seed()
    _fresh_cfg(EMAIL_AUTO_SEND="false")
    sent = []
    stats = s7.launch(adder=lambda *a: sent.append(a))
    assert sent == [] and stats["dry_run"] is True and stats["approved_waiting"] >= 1


def test_launch_sends_only_gated_contacts():
    good = _seed()
    stale = _seed(age_days=45)
    risky = _seed(email_status="risky")
    _fresh_cfg(EMAIL_AUTO_SEND="true", DAILY_LAUNCH_CAP="50")
    sent = []
    stats = s7.launch(adder=lambda email, *a: sent.append(email))
    mine = {f"sam{i}@brand{i}.com" for i in (_n[0] - 2, _n[0] - 1, _n[0])}
    assert [e for e in sent if e in mine] == [f"sam{_n[0] - 2}@brand{_n[0] - 2}.com"]   # only the fresh+valid one
    with get_session() as s:
        assert s.get(Sequence, good).state == "launched"
        assert s.get(Sequence, stale).state == "approved"
        assert s.get(Sequence, risky).state == "approved"
        kinds = {x.kind for x in s.query(s7.LinkedInTask).filter_by(contact_id=s.get(Sequence, good).contact_id)}
        assert kinds == {"connect", "dm"}                   # queued for the launched contact only


def test_suppressed_domain_is_never_sent():
    blocked = _seed(suppressed=True)
    _fresh_cfg(EMAIL_AUTO_SEND="true", DAILY_LAUNCH_CAP="50")
    sent = []
    s7.launch(adder=lambda email, *a: sent.append(email))
    with get_session() as s:
        assert s.get(Sequence, blocked).state == "approved"
        assert all(not e.endswith(f"brand{_n[0]}.com") for e in sent)


def test_daily_cap_respected():
    for _ in range(3):
        _seed()
    _fresh_cfg(EMAIL_AUTO_SEND="true", DAILY_LAUNCH_CAP="1")
    with get_session() as s:
        already = s.query(Sequence).filter(Sequence.state == "launched").count()
    sent = []
    s7.launch(adder=lambda *a: sent.append(a))
    # cap counts launches made today, so nothing new may go once the cap is reached
    assert len(sent) == 0 if already >= 1 else len(sent) <= 1
    _fresh_cfg(DAILY_LAUNCH_CAP="15", EMAIL_AUTO_SEND="false")


def test_missing_postal_address_refuses_to_launch():
    _seed()
    _fresh_cfg(EMAIL_AUTO_SEND="true", SENDER_POSTAL_ADDRESS="")
    stats = s7.launch(adder=lambda *a: None)        # tracked(): exception is caught + recorded
    assert stats == {}
    _fresh_cfg(SENDER_POSTAL_ADDRESS="1 Test St, Karachi", EMAIL_AUTO_SEND="false")


def _launched_ids(ids):
    with get_session() as s:
        return [i for i in ids if s.get(Sequence, i).state == "launched"]


def test_catchall_capped_at_share_of_daily_cap():
    with get_session() as s:                      # isolate from earlier tests' approved queue
        for q in s.query(Sequence).filter(Sequence.state == "approved"):
            q.state = "parked"
    ids = [_seed(email_status="catch_all", apollo="verified") for _ in range(4)]
    no_apollo = _seed(email_status="catch_all")
    _fresh_cfg(EMAIL_AUTO_SEND="true", DAILY_LAUNCH_CAP="10", CATCHALL_MAX_SHARE="0.2")
    s7.launch(adder=lambda *a: None)
    assert len(_launched_ids(ids)) == 2           # 20% of 10
    assert _launched_ids([no_apollo]) == []       # catch-all without Apollo "verified" never goes
    _fresh_cfg(EMAIL_AUTO_SEND="false", DAILY_LAUNCH_CAP="15")


def test_second_contact_at_same_company_waits_gap_days():
    with get_session() as s:
        for q in s.query(Sequence).filter(Sequence.state == "approved"):
            q.state = "parked"
    first = _seed()
    with get_session() as s:
        acc_id = s.get(Contact, s.get(Sequence, first).contact_id).account_id
    second = _seed(account_id=acc_id)
    _fresh_cfg(EMAIL_AUTO_SEND="true", DAILY_LAUNCH_CAP="50", ACCOUNT_CONTACT_GAP_DAYS="7")
    s7.launch(adder=lambda *a: None)
    s7.launch(adder=lambda *a: None)              # a later run the same day still holds it back
    assert _launched_ids([first, second]) == [first]
    with get_session() as s:                      # 8 days later it may go
        s.get(Sequence, first).launched_at = datetime.utcnow() - timedelta(days=8)
    s7.launch(adder=lambda *a: None)
    assert _launched_ids([second]) == [second]
    _fresh_cfg(EMAIL_AUTO_SEND="false", DAILY_LAUNCH_CAP="15")


def test_apollo_failure_keeps_account_for_retry(monkeypatch):
    from agents import agent_04_enricher as e4
    from integrations import apollo_people
    create_all_tables()
    with get_session() as s:
        s.add(Account(domain="retry-me.com", name="R", source="google", status="qualified",
                      score=70, sources_seen=[], import_origins=[], burned_signals=[], disqualifiers=[]))

    def boom(domain, limit=None):
        raise apollo_people.ApolloError("/mixed_people/api_search 403: free plan")
    monkeypatch.setattr(e4.apollo_people, "find_people", boom)
    stats = e4.run(limit=50)
    with get_session() as s:
        assert s.query(Account).filter_by(domain="retry-me.com").one().status == "qualified"
    assert stats["apollo_errors"] >= 1 and stats["accounts"] == 0
