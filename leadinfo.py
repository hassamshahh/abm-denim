"""Lead profiles: copy Apollo company/person data onto our rows, and build every useful link.

Apollo data arrives for free with calls we already pay for:
  - company search rows (sourcer, 1 credit per page) -> apply_org
  - people/match (enricher, 1 credit per email) returns the person AND their organization
    -> apply_person + apply_org
Nothing here calls Apollo. The whole payload is kept in apollo_raw so fields we do not
show yet are never lost.
"""
from datetime import datetime
from urllib.parse import quote

_ORG_LINKS = {"website": "website_url", "linkedin": "linkedin_url", "twitter": "twitter_url",
              "facebook": "facebook_url", "crunchbase": "crunchbase_url", "angellist": "angellist_url",
              "blog": "blog_url"}
_PERSON_LINKS = {"linkedin": "linkedin_url", "twitter": "twitter_url", "facebook": "facebook_url",
                 "github": "github_url"}
_DROP = {"employment_history"}          # large and not needed on the dashboard


def _clean_url(u) -> str | None:
    u = str(u or "").strip()
    if not u:
        return None
    if not u.lower().startswith(("http://", "https://")):
        u = "https://" + u.lstrip("/")
    return u[:500]


def _set(obj, attr: str, val, overwrite: bool = True):
    if val in (None, "", [], {}):
        return
    if overwrite or getattr(obj, attr, None) in (None, "", [], {}):
        setattr(obj, attr, val)


def apply_org(acc, org: dict | None, now: datetime | None = None) -> bool:
    """Fill the account's company profile from an Apollo organization dict. Returns True if used."""
    if not org or not isinstance(org, dict):
        return False
    _set(acc, "apollo_org_id", org.get("id"))
    _set(acc, "name", org.get("name"), overwrite=False)
    ind = org.get("industry") or (org.get("industries") or [None])[0]
    _set(acc, "industry", str(ind).strip().title()[:120] if ind else None)
    kw = org.get("keywords")
    if isinstance(kw, list):
        _set(acc, "keywords", [str(k)[:60] for k in kw[:40]])
    _set(acc, "description", (org.get("short_description") or org.get("seo_description") or "")[:4000] or None)
    _set(acc, "city", org.get("city"))
    _set(acc, "state", org.get("state"))
    _set(acc, "country", org.get("country"))
    ph = (org.get("primary_phone") or {}).get("sanitized_number") or org.get("sanitized_phone") or org.get("phone")
    _set(acc, "phone", str(ph)[:60] if ph else None)
    fy = org.get("founded_year")
    _set(acc, "founded_year", int(fy) if str(fy or "").isdigit() else None)
    _set(acc, "logo_url", _clean_url(org.get("logo_url")))
    if org.get("estimated_num_employees") and not acc.employees:
        acc.employees = int(org["estimated_num_employees"])
    rev = org.get("organization_revenue") or org.get("annual_revenue")
    if rev and not acc.est_revenue_usd:
        try:
            acc.est_revenue_usd = int(float(rev))
        except (TypeError, ValueError):
            pass
    links = dict(acc.links or {})
    for k, f in _ORG_LINKS.items():
        if (u := _clean_url(org.get(f))):
            links[k] = u
    acc.links = links or None
    raw = dict(acc.apollo_raw or {})
    raw.update({k: v for k, v in org.items() if k not in _DROP})
    acc.apollo_raw = raw
    acc.apollo_synced_at = now or datetime.utcnow()
    return True


def apply_person(c, person: dict | None) -> bool:
    if not person or not isinstance(person, dict):
        return False
    _set(c, "seniority", person.get("seniority"))
    deps = person.get("departments")
    if isinstance(deps, list):
        _set(c, "departments", [str(d)[:60] for d in deps[:10]])
    _set(c, "headline", (person.get("headline") or "")[:300] or None)
    _set(c, "city", person.get("city"))
    _set(c, "state", person.get("state"))
    _set(c, "country", person.get("country"))
    _set(c, "photo_url", _clean_url(person.get("photo_url")))
    _set(c, "linkedin_url", person.get("linkedin_url"), overwrite=False)
    links = dict(c.links or {})
    for k, f in _PERSON_LINKS.items():
        if (u := _clean_url(person.get(f))):
            links[k] = u
    c.links = links or None
    raw = {k: v for k, v in person.items() if k not in _DROP and k != "organization"}
    c.apollo_raw = {**(c.apollo_raw or {}), **raw}
    return True


# ---------- links shown on the dashboard ----------
def account_links(acc) -> list[tuple[str, str]]:
    """(label, url) for a company, most useful first. Always includes research shortcuts."""
    L = acc.links or {}
    q = quote(acc.name or acc.domain)
    out = [("Website", L.get("website") or f"https://{acc.domain}")]
    for k, label in [("linkedin", "LinkedIn"), ("twitter", "X / Twitter"), ("facebook", "Facebook"),
                     ("crunchbase", "Crunchbase"), ("angellist", "AngelList"), ("blog", "Blog")]:
        if L.get(k):
            out.append((label, L[k]))
    if acc.apollo_org_id:
        out.append(("Apollo", f"https://app.apollo.io/#/organizations/{quote(acc.apollo_org_id)}"))
    out += [("Instagram search", f"https://www.google.com/search?q={q}+site%3Ainstagram.com"),
            ("Amazon store", f"https://www.amazon.com/s?k={q}"),
            ("Import records", f"https://www.importyeti.com/search?q={q}"),
            ("Reviews", f"https://www.google.com/search?q={q}+jeans+reviews+fit"),
            ("News", f"https://www.google.com/search?q={q}&tbm=nws")]
    return out


def contact_links(c) -> list[tuple[str, str]]:
    L = c.links or {}
    out = []
    if c.linkedin_url or L.get("linkedin"):
        out.append(("LinkedIn", c.linkedin_url or L["linkedin"]))
    for k, label in [("twitter", "X / Twitter"), ("facebook", "Facebook"), ("github", "GitHub")]:
        if L.get(k):
            out.append((label, L[k]))
    if c.apollo_id:
        out.append(("Apollo", f"https://app.apollo.io/#/people/{quote(c.apollo_id)}"))
    return out


def location(obj) -> str:
    return ", ".join(x for x in [obj.city, obj.state] if x) or (obj.country or "")
