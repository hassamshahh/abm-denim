"""Apollo company search for sourcing (Agent 01). Paid Apollo plan only.

POST /api/v1/mixed_companies/search  (1 credit per page that returns results)
Filters live in config.ICP["apollo_companies"]. Only US-headquartered, brand-like rows are
returned; Agent 02 later judges women's-only, US-made and luxury.
"""
import logging
import re

from config import ICP
from integrations.apollo_people import ApolloError, _post

logger = logging.getLogger(__name__)


def _is_noise(org: dict) -> bool:
    f = ICP["apollo_companies"]
    words = set(re.findall(r"[a-z]+", (org.get("name") or "").lower()))
    if words & set(f["name_block_words"]):
        return True
    country = (org.get("country") or "").strip()
    return bool(country) and country != "United States"


def search(keywords: list[str], page: int) -> tuple[list[dict], int]:
    """Return (accounts, total_pages) for one keyword query and page."""
    f = ICP["apollo_companies"]
    data = _post("/mixed_companies/search", {
        "q_organization_keyword_tags": keywords,
        "organization_locations": f["organization_locations"],
        "organization_num_employees_ranges": f["organization_num_employees_ranges"],
        "not_organization_naics_codes": f["not_organization_naics_codes"],
        "page": page,
        "per_page": f["per_page"],
    })
    orgs = (data.get("organizations") or []) + (data.get("accounts") or [])
    out = []
    for o in orgs:
        domain = o.get("primary_domain") or o.get("domain")
        if not domain or _is_noise(o):
            continue
        rev = o.get("organization_revenue") or None
        out.append({"domain": domain.lower(), "name": o.get("name"), "source": "apollo",
                    "revenue": int(rev) if rev else None,
                    "employees": o.get("estimated_num_employees"), "org": o})
    total_pages = int((data.get("pagination") or {}).get("total_pages") or 1)
    return out, total_pages


__all__ = ["search", "ApolloError"]
