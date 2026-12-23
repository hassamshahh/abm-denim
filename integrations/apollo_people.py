"""Apollo: PEOPLE ONLY. Finds decision-makers at a known company domain.

Never used for company discovery (Apify does that). Endpoints per Apollo docs at time
of writing; verify at setup:
  POST /api/v1/mixed_people/api_search   (search, no email in response)
  POST /api/v1/people/match              (reveal email by person id)
Auth: X-Api-Key header.
"""
import logging
import re

import httpx

from config import ICP, get_config

logger = logging.getLogger(__name__)

BASE = "https://api.apollo.io/api/v1"
_PLACEHOLDERS = ("email_not_unlocked", "not_unlocked", "domain.com")


class ApolloError(RuntimeError):
    """Apollo call failed (plan, auth, network). Distinct from 'no people found'."""


_SENIORITY_RANK = {"owner": 0, "founder": 0, "c_suite": 1, "partner": 1, "vp": 2, "head": 2,
                   "director": 3, "manager": 4, "senior": 5}
_BONUS_WORDS = ("sourcing", "production", "denim", "men", "supply chain")


def _excluded(title: str) -> bool:
    t = title.lower()
    words = set(re.findall(r"[a-z]+", t))
    f = ICP["apollo_people"]
    for w in f["person_not_titles"]:          # whole words: "intern" must not hit "international"
        tail = r"\w*" if w.endswith("merchandis") else r"s?\b"
        if re.search(r"\b" + re.escape(w) + tail, t):
            return True
    if words & set(f["local_not_title_words"]):
        return True
    womens = bool(words & {"women", "womens"}) or "women" in t
    mens = bool(words & {"men", "mens", "menswear"})
    return womens and not mens


def persona_for_title(title: str | None) -> str | None:
    t = (title or "").lower()
    if not t or _excluded(t):
        return None
    for persona, keys in ICP["personas"].items():
        if any(k in t for k in keys):
            return persona
    return None


def rank_people(people: list[dict], limit: int) -> list[dict]:
    """Pick up to `limit` contacts, one per persona first, best person per persona,
    personas ordered by company size (founder first at small brands)."""
    cands = []
    small = False
    for p in people:
        persona = persona_for_title(p.get("title"))
        if not persona or not p.get("id"):
            continue
        emp = (p.get("organization") or {}).get("estimated_num_employees")
        if emp and emp <= ICP["small_company_max_employees"]:
            small = True
        title = (p.get("title") or "").lower()
        score = _SENIORITY_RANK.get(p.get("seniority") or "", 6) * 10 \
            - sum(3 for w in _BONUS_WORDS if w in title)
        cands.append((score, persona, p))
    order = ICP["persona_order_small" if small else "persona_order_large"]
    cands.sort(key=lambda c: (c[0], order.index(c[1])))
    chosen, used = [], set()
    for persona in order:                         # best of each persona, in persona order
        for score, ps, p in cands:
            if ps == persona and p["id"] not in used:
                chosen.append((ps, p)); used.add(p["id"]); break
    for score, ps, p in cands:                    # then fill with the next-best people
        if len(chosen) >= limit:
            break
        if p["id"] not in used:
            chosen.append((ps, p)); used.add(p["id"])
    return [{"apollo_id": p.get("id"), "persona": ps,
             "name": p.get("name") or " ".join(filter(None, [p.get("first_name"), p.get("last_name")])),
             "title": p.get("title"), "linkedin_url": p.get("linkedin_url"), "raw": p}
            for ps, p in chosen[:limit]]


def _post(path: str, body: dict) -> dict:
    key = get_config().apollo_api_key
    if not key:
        raise ApolloError("APOLLO_API_KEY not set")
    try:
        r = httpx.post(f"{BASE}{path}", timeout=30, json=body,
                       headers={"X-Api-Key": key, "Content-Type": "application/json"})
    except httpx.HTTPError as e:
        raise ApolloError(f"{path}: {e}") from e
    if r.status_code >= 300:
        raise ApolloError(f"{path} {r.status_code}: {r.text[:200]}")
    return r.json()


def find_people(domain: str, limit: int | None = None) -> list[dict]:
    """Ranked decision-makers at a company domain (see ICP['apollo_people']).
    Raises ApolloError if Apollo fails, so the caller can retry the account later."""
    f = ICP["apollo_people"]
    data = _post("/mixed_people/api_search", {
        "q_organization_domains_list": [domain],
        "person_titles": f["person_titles"],
        "include_similar_titles": f["include_similar_titles"],
        "person_seniorities": f["person_seniorities"],
        "person_not_titles": f["person_not_titles"],
        "per_page": f["per_page"],
    })
    return rank_people(data.get("people", []), limit or get_config().max_contacts_per_account)


def reveal_email(apollo_id: str) -> tuple[str | None, str | None, dict]:
    """(work email, Apollo email_status, full person incl. its organization). 1 Apollo credit
    per match; the profile comes in the same response, so keeping it costs nothing extra.
    Never asks for phone numbers or personal emails (those cost extra credits). Raises ApolloError."""
    if not apollo_id:
        return None, None, {}
    person = _post("/people/match", {"id": apollo_id, "reveal_personal_emails": False}).get("person") or {}
    email = str(person.get("email") or "").lower()
    if "@" not in email or any(p in email for p in _PLACEHOLDERS):
        return None, person.get("email_status"), person
    return email, person.get("email_status"), person
