import os
import sys
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
os.environ["DATABASE_URL"] = "sqlite:///:memory:"

from agents.agent_01_sourcer import domain_of                       # noqa: E402
from agents.agent_03_scorer import passes, score_account            # noqa: E402
from db import Account, Contact, is_sendable                        # noqa: E402
from integrations.verifier import map_mv, map_reoon                 # noqa: E402


def contact(status, age_days=1, email="a@b.com", apollo=None):
    return Contact(email=email, verify_status=status, apollo_email_status=apollo,
                   verified_at=datetime.utcnow() - timedelta(days=age_days))


def test_catch_all_needs_apollo_verified():
    assert is_sendable(contact("catch_all", apollo="verified"))
    assert not is_sendable(contact("catch_all"))                       # no second opinion
    assert not is_sendable(contact("catch_all", apollo="unverified"))
    assert not is_sendable(contact("catch_all", apollo="verified", age_days=45))
    assert not is_sendable(contact("risky", apollo="verified"))        # only catch_all qualifies


def test_apollo_title_filter_and_ranking():
    from integrations.apollo_people import persona_for_title, rank_people
    assert persona_for_title("Director of Production and Global Sourcing") == "sourcing"
    assert persona_for_title("Director of International Sourcing") == "sourcing"   # not "intern"
    for noise in ["Visual Merchandiser", "Vice President of Stores", "CTO & Technical Co-Founder",
                  "Director of Women's Product Development", "Marketing Director", "Head of People"]:
        assert persona_for_title(noise) is None, noise
    assert persona_for_title("Men's & Women's Design Director") == "buyer"
    people = [
        {"id": "1", "title": "COO", "seniority": "c_suite"},
        {"id": "2", "title": "Director of Production and Global Sourcing", "seniority": "director"},
        {"id": "3", "title": "Co-Founder", "seniority": "founder"},
        {"id": "4", "title": "Merchandiser", "seniority": "manager"},
        {"id": "5", "title": "Visual Merchandiser", "seniority": "manager"},
    ]
    picked = rank_people(people, 3)
    assert [p["persona"] for p in picked] == ["sourcing", "founder", "buyer"]
    assert picked[0]["apollo_id"] == "1"        # c_suite outranks director within a persona
    small = [{**p, "organization": {"estimated_num_employees": 8}} for p in people]
    assert rank_people(small, 3)[0]["persona"] == "founder"   # founder first at small brands


def test_gate_blocks_everything_but_fresh_valid():
    assert is_sendable(contact("valid"))
    assert not is_sendable(contact("unknown"))
    assert not is_sendable(contact("risky"))
    assert not is_sendable(contact("invalid"))
    assert not is_sendable(contact("valid", age_days=45))
    assert not is_sendable(Contact(email="a@b.com", verify_status="valid", verified_at=None))
    assert not is_sendable(contact("valid", email=None))


def test_verifier_mappings_fail_closed():
    assert map_mv("ok") == "valid"
    assert map_mv("catch_all") == "recheck" and map_mv("unknown") == "recheck"
    assert map_mv("invalid") == "invalid"
    assert map_reoon("safe") == "valid"
    assert map_reoon("catch_all") == "catch_all" and map_reoon("role_account") == "risky"
    assert map_reoon("spamtrap") == "invalid"


def acct(**kw):
    base = dict(imports_denim_offshore=False, est_pcs_per_run=None, est_revenue_usd=None,
                mens_jeans_core=False, segment=None, burned_signals=[], disqualifiers=[])
    base.update(kw)
    return Account(domain="x.com", source="google", **base)


def test_scoring_strong_account_passes():
    a = acct(imports_denim_offshore=True, est_pcs_per_run=4000, mens_jeans_core=True,
             segment="growing_dtc", burned_signals=[{"type": "review_shade"}, {"type": "stockout"}])
    s, _ = score_account(a)
    assert s == 90 and passes(a, s, 60, has_contact=False)


def test_disqualifier_overrides_score():
    a = acct(imports_denim_offshore=True, est_pcs_per_run=4000, mens_jeans_core=True,
             segment="catalogue", disqualifiers=["womens_only"])
    s, _ = score_account(a)
    assert not passes(a, s, 60, has_contact=False)


def test_weak_account_rejected():
    a = acct(mens_jeans_core=True)
    s, _ = score_account(a)
    assert not passes(a, s, 60, has_contact=False)


def test_domain_normalisation_and_blocklist():
    assert domain_of("https://www.shop.example-denim.com/products/x") == "example-denim.com"
    assert domain_of("https://www.amazon.com/dp/123") is None


def test_sourcer_upsert_handles_duplicate_domains_in_one_batch():
    from agents import agent_01_sourcer as a1
    rows = [{"domain": "dupe-batch.com", "name": "A", "source": "google"},
            {"domain": "dupe-batch.com", "name": "A again", "source": "google"},
            {"domain": "dupe-batch.com", "name": "A", "source": "amazon"}]
    assert a1._upsert(rows) == 1
    assert a1._upsert(rows) == 0
