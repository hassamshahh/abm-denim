"""Lead profiles from Apollo, the Leads page (views, filters, CSV) and Postmaster Tools."""
import csv
import io
import os
import sys
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")
os.environ.setdefault("SENDER_NAME", "Test Sender")
os.environ["DISABLE_SCHEDULER"] = "true"
os.environ["DASHBOARD_PASSWORD"] = "correct-horse-battery"

import pytest                                                         # noqa: E402
from fastapi.testclient import TestClient                             # noqa: E402

import config                                                         # noqa: E402
import inboxes                                                        # noqa: E402
import leadinfo                                                       # noqa: E402
from agents import agent_04_enricher as e4                            # noqa: E402
from db import Account, Contact, Sequence, create_all_tables, get_session  # noqa: E402
from integrations import postmaster                                   # noqa: E402
from integrations.verifier import VerifyResult                        # noqa: E402

create_all_tables()

ORG = {"id": "org123", "name": "Ridge Denim Co", "industry": "apparel & fashion", "keywords": ["denim", "jeans"],
       "short_description": "Rugged jeans for working men.", "city": "Austin", "state": "Texas",
       "country": "United States", "primary_phone": {"sanitized_number": "+15125550100"}, "founded_year": 2014,
       "logo_url": "https://logo.example/r.png", "website_url": "http://ridgedenim.com",
       "linkedin_url": "http://www.linkedin.com/company/ridge", "twitter_url": "", "facebook_url": "https://fb.com/ridge",
       "estimated_num_employees": 42, "employment_history": ["x"] * 3}
PERSON = {"id": "per1", "name": "Dana Cole", "title": "Founder", "seniority": "founder", "departments": ["master_ops"],
          "headline": "Founder at Ridge", "city": "Austin", "state": "Texas", "linkedin_url": "http://linkedin.com/in/dana",
          "twitter_url": "https://x.com/dana", "photo_url": "https://img.example/d.jpg", "organization": ORG,
          "employment_history": [{"org": "old"}]}


def client():
    from server import app
    c = TestClient(app)
    assert c.post("/dashboard/login", data={"password": "correct-horse-battery"},
                  follow_redirects=False).status_code == 303
    return c


def _acc(domain, **kw):
    with get_session() as s:
        a = Account(domain=domain, name=kw.pop("name", domain.split(".")[0].title()), source=kw.pop("source", "apollo"),
                    status=kw.pop("status", "enriched"), score=kw.pop("score", 70), sources_seen=[],
                    import_origins=[], burned_signals=[], disqualifiers=[], **kw)
        s.add(a)
        s.flush()
        return a.id


def test_apply_org_and_person_map_fields_and_links():
    a = Account(domain="ridgedenim.com", source="apollo", sources_seen=[], import_origins=[], burned_signals=[],
                disqualifiers=[])
    assert leadinfo.apply_org(a, ORG)
    assert (a.industry, a.state, a.city, a.phone, a.founded_year, a.employees) == \
        ("Apparel & Fashion", "Texas", "Austin", "+15125550100", 2014, 42)
    assert a.links["linkedin"] == "http://www.linkedin.com/company/ridge" and "twitter" not in a.links
    assert "employment_history" not in a.apollo_raw and a.apollo_raw["id"] == "org123"
    labels = dict(leadinfo.account_links(a))
    assert labels["Apollo"].endswith("/organizations/org123") and "Import records" in labels
    c = Contact(account_id=1, name="Dana Cole")
    assert leadinfo.apply_person(c, PERSON)
    assert c.seniority == "founder" and c.links["twitter"] == "https://x.com/dana"
    assert "organization" not in c.apollo_raw and "employment_history" not in c.apollo_raw
    assert not leadinfo.apply_org(a, None) and not leadinfo.apply_person(c, "junk")


def test_enricher_keeps_apollo_profile_at_no_extra_cost(monkeypatch):
    aid = _acc("ridgedenim.com", status="qualified", score=95, name="Ridge")
    monkeypatch.setattr(e4.apollo_people, "find_people", lambda d, limit=None: [
        {"apollo_id": "per1", "persona": "founder", "name": "Dana Cole", "title": "Founder",
         "linkedin_url": None, "raw": {"id": "per1", "seniority": "founder"}}] if d == "ridgedenim.com" else [])
    calls = []
    monkeypatch.setattr(e4.apollo_people, "reveal_email",
                        lambda pid: calls.append(pid) or ("dana@ridgedenim.com", "verified", PERSON))
    monkeypatch.setattr(e4, "verify_email", lambda e: VerifyResult("valid", "millionverifier"))
    e4.run(limit=50)
    assert calls == ["per1"]                                    # still exactly one paid call per person
    with get_session() as s:
        a = s.get(Account, aid)
        c = a.contacts[0]
        assert a.industry == "Apparel & Fashion" and a.apollo_org_id == "org123" and a.apollo_synced_at
        assert c.linkedin_url == "http://linkedin.com/in/dana" and c.city == "Austin"


def test_leads_views_filters_sort_and_csv():
    a1 = _acc("alpha-jeans.com", name="Alpha Jeans", industry="Apparel & Fashion", state="California", score=88,
              links={"linkedin": "https://linkedin.com/company/alpha"}, apollo_org_id="orgA")
    a2 = _acc("beta-denim.com", name="Beta Denim", industry="Retail", state="New York", score=61)
    with get_session() as s:
        s.add(Contact(account_id=a1, name="Zed Founder", title="Founder", persona="founder",
                      email="zed@alpha-jeans.com", verify_status="valid", apollo_id="pZ",
                      linkedin_url="https://linkedin.com/in/zed"))
        s.add(Contact(account_id=a2, name="Bo Buyer", title="Buyer", persona="buyer", email="bo@beta-denim.com",
                      verify_status="catch_all"))
    c = client()
    t = c.get("/dashboard/pipeline?industry=Retail").text
    assert "Beta Denim" in t and "Alpha Jeans" not in t and "industry: Retail" in t
    t = c.get("/dashboard/pipeline?q=zed").text                      # search by person name
    assert "Alpha Jeans" in t and "Beta Denim" not in t
    t = c.get("/dashboard/pipeline?state=California&view=people").text
    assert "Zed Founder" in t and "https://linkedin.com/in/zed" in t and "/people/pZ" in t
    t = c.get("/dashboard/pipeline?sort=score&dir=asc&min_score=60&q=-")
    assert t.status_code == 200
    t = c.get("/dashboard/pipeline").text
    assert "Breakdown" in t and "Apparel &amp; Fashion" in t and "Export CSV" in t
    r = c.get("/dashboard/pipeline?format=csv&industry=Apparel%20%26%20Fashion&state=California")
    assert r.headers["content-type"].startswith("text/csv")
    rows = list(csv.DictReader(io.StringIO(r.text)))
    assert [x["brand"] for x in rows] == ["Alpha Jeans"] and rows[0]["decision_maker"] == "Zed Founder"
    assert rows[0]["apollo_org"].endswith("orgA")
    r = c.get("/dashboard/pipeline?format=csv&view=people&q=bo")
    assert list(csv.DictReader(io.StringIO(r.text)))[0]["email"] == "bo@beta-denim.com"
    assert c.get("/dashboard/pipeline?sort=bogus&view=bogus&page_no=99").status_code == 200


def test_account_detail_shows_profile_links_timeline_and_escapes_raw():
    aid = _acc("gamma.com", name="Gamma", industry="Apparel & Fashion", city="Austin", state="Texas",
               phone="+1 512", description="Jeans <b>bold</b>", apollo_org_id="orgG",
               links={"website": "https://gamma.com", "linkedin": "https://linkedin.com/company/gamma"},
               apollo_raw={"name": "<script>alert(1)</script>"})
    with get_session() as s:
        c = Contact(account_id=aid, name="Gia", title="Head of Production", persona="sourcing",
                    email="gia@gamma.com", verify_status="valid", apollo_id="pG",
                    linkedin_url="https://linkedin.com/in/gia", apollo_raw={"x": 1})
        s.add(c)
        s.flush()
        s.add(Sequence(contact_id=c.id, steps={}, state="pending"))
    t = client().get(f"/dashboard/account/{aid}").text
    for want in ("Apparel &amp; Fashion", "Austin, Texas", "+1 512", "https://linkedin.com/company/gamma",
                 "/organizations/orgG", "/people/pG", "https://linkedin.com/in/gia", "Timeline",
                 "Sequence drafted for Gia", "Company data from Apollo", "Import records", "sequence pending"):
        assert want in t, want
    assert "<script>alert(1)" not in t and "&lt;script&gt;" in t and "<b>bold</b>" not in t


def test_postmaster_parsing(monkeypatch):
    def fake(method, path, body=None):
        if path == "domains":
            return {"domains": [{"name": "domains/one.com", "verificationState": "VERIFIED", "permission": "OWNER"}]}
        if path.endswith("complianceStatus"):
            return {"complianceData": {"deliverabilityStatusVerdict": {"state": {"status": "NEEDS_WORK"},
                                                                       "reason": "MESSAGE_VOLUME_LOW"},
                                       "rowData": [{"requirement": "SPF", "status": {"status": "COMPLIANT"}}],
                                       "oneClickUnsubscribeVerdict": {"status": {"status": "COMPLIANT"}}}}
        m = body["metricDefinitions"][0]["name"]
        if m == "tls_rate":
            raise postmaster.PostmasterError("Postmaster 400: bad metric")
        return {"domainStats": [{"metric": m, "date": {"year": 2026, "month": 12, "day": 22},
                                 "value": {"doubleValue": 0.001}}]}
    monkeypatch.setattr(postmaster, "_call", fake)
    assert postmaster.list_domains() == [{"domain": "one.com", "verified": True, "permission": "OWNER"}]
    comp = postmaster.compliance("one.com")
    assert comp["status"] == "NEEDS_WORK" and ("SPF", "COMPLIANT") in comp["rows"]
    assert ("One-click unsubscribe", "COMPLIANT") in comp["rows"]
    days, errors = postmaster.stats("one.com", date(2026, 12, 20), date(2026, 12, 23))
    assert days["2026-12-22"]["spam_rate"] == 0.001 and len(errors) == 1


def test_inboxes_page_postmaster_states(monkeypatch):
    snap = {"range": "7d", "start": date(2026, 12, 17), "end": date(2026, 12, 23), "fetched": 0, "inboxes": [],
            "domains": {"one.com": [], "two.com": []}, "warmup_days": [], "campaign": None, "totals": {},
            "campaign_daily": [], "campaign_error": None}
    monkeypatch.setenv("INSTANTLY_API_KEY", "k")
    config._cfg = None
    monkeypatch.setattr(inboxes, "snapshot", lambda r="7d", fresh=False: snap)
    monkeypatch.setattr(inboxes, "dns_for", lambda d, p=None, fresh=False: {"mx": (True, "x")})
    c = client()
    assert "Connect Google Postmaster Tools" in c.get("/dashboard/inboxes").text
    monkeypatch.setattr(inboxes, "postmaster", lambda r, d, fresh=False: {"configured": True, "error": None, "domains": {
        "one.com": {"listed": True, "verified": True, "errors": [], "latest": {"spam_rate": 0.0005},
                    "days": {"2026-12-22": {"spam_rate": 0.0005}},
                    "compliance": {"status": "COMPLIANT", "reason": None, "rows": [("SPF", "COMPLIANT")]}},
        "two.com": {"listed": False, "verified": False, "errors": [], "latest": {}, "days": {}, "compliance": None}}})
    t = c.get("/dashboard/inboxes").text
    assert "meets Gmail rules" in t and "0.05%" in t and "not added" in t and "SPF ✓" in t
    config._cfg = None
