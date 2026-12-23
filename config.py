"""ABM Denim outbound system: configuration + ICP constants.

ICP source: ABM Denim.pdf (Order Ten Program). Keep this file the single place
where targeting numbers live.
"""
import os
from dataclasses import dataclass, field

from dotenv import load_dotenv

load_dotenv()


def _env(name: str, default: str = "") -> str:
    return os.getenv(name, default)


# --- ICP (from the offer PDF) ---
ICP = {
    "min_pcs_per_run": 2000,
    "max_pcs_per_run": 10000,
    "min_annual_revenue_usd": 500_000,
    "segments": ["catalogue", "volume", "growing_dtc"],
    # Title keywords -> persona (matched case-insensitively against the Apollo title).
    "personas": {
        "founder": ["founder", "co-founder", "owner", "ceo", "chief executive", "president"],
        "sourcing": ["sourcing", "production", "supply chain", "technical design",
                     "head of operations", "coo", "chief operating", "vp operations",
                     "vice president of operations", "director of operations"],
        "buyer": ["buyer", "buying", "merchandis", "head of product", "product development",
                  "product developer", "creative director", "design director", "denim"],
    },
    # Apollo people search filters (Agent 04). Tuned 2026-12-22 on live results:
    # exact titles only, manager level and up, and no women's-only, retail-store or
    # tech/marketing roles (those were the noise in the test).
    "apollo_people": {
        "person_titles": [
            "founder", "co-founder", "owner", "ceo", "president", "coo", "chief operating officer",
            "head of sourcing", "director of sourcing", "sourcing director", "sourcing manager",
            "vp sourcing", "global sourcing", "head of production", "director of production",
            "production director", "production manager", "vp production", "supply chain",
            "head of operations", "vp operations", "director of operations", "technical designer",
            "head of product", "product development", "product developer", "denim",
            "buyer", "head of buying", "merchandising director", "merchandise manager",
            "design director", "creative director",
        ],
        "person_seniorities": ["owner", "founder", "c_suite", "partner", "vp", "head",
                               "director", "manager", "senior"],
        "person_not_titles": [
            "assistant", "intern", "visual merchandis", "store", "stores", "retail", "sales",
            "marketing", "video", "photo", "content", "social media", "ecommerce", "e-commerce",
            "customer", "technology", "engineer", "finance", "recruit",
        ],
        # Checked in our code only, as whole words (too short or too broad for Apollo's filter).
        # "women" is dropped unless the title also covers men's.
        "local_not_title_words": ["cto", "hr", "people", "coordinator", "analyst"],
        "include_similar_titles": False,
        "per_page": 25,
    },
    # Who to email first at a company: lower number = earlier. Founder first at small brands
    # (they decide everything), sourcing/production first at bigger ones (they own factories).
    "persona_order_small": ["founder", "sourcing", "buyer"],
    "persona_order_large": ["sourcing", "founder", "buyer"],
    "small_company_max_employees": 25,
    # Searches that surface men's denim brands (Apify Google SERP).
    # The first live run returned mostly retailers, listicles and competitors, so queries now
    # ask for brand pages and exclude review/listicle words; DOMAIN_BLOCKLIST drops the rest.
    "google_queries": [
        '"men\'s jeans" "our story" brand -best -review -reddit',
        '"men\'s denim" brand "free shipping" -women -best -review',
        '"jeans for men" "shop all" brand -best -top -review',
        '"men\'s stretch jeans" brand -best -review -amazon',
        '"western jeans" men\'s brand -best -review',
        '"workwear jeans" men\'s brand -best -review',
        '"athletic fit jeans" men brand -best -review',
    ],
    "disqualify": ["womens_only", "under_moq", "us_made_vertical", "luxury_selvedge_japan"],
    # Apollo company search (Agent 01, source "apollo"; needs a paid Apollo plan). Tuned 2026-12-22
    # on ~110 live results: keyword tags find US denim brands; the exclusions below remove the
    # noise seen (denim mills, overseas factories with a US listing, trade shows, media).
    # Women's-only / US-made / luxury are judged later by Agent 02, not here.
    "apollo_companies": {
        "keyword_queries": [["men's jeans"], ["mens jeans"], ["denim"], ["jeans"],
                            ["western wear", "jeans"], ["workwear", "denim"]],
        "organization_locations": ["United States"],
        "organization_num_employees_ranges": ["5,10", "11,50", "51,200", "201,500"],
        # textile mills, ad/PR agencies, event organisers (trade shows), publishers/blogs
        "not_organization_naics_codes": ["313", "5418", "5619", "5111", "5191"],
        "name_block_words": ["textile", "textiles", "mill", "mills", "show", "magazine", "blog",
                             "media", "agency", "pvt", "jsc", "ltd"],
        "per_page": 100,
        "pages_per_run": 1,          # 1 Apollo credit per page that returns results
    },
}

# Scoring weights (100 pts). Pass threshold: MIN_ACCOUNT_SCORE (default 60).
SCORE_WEIGHTS = {
    "imports_denim_offshore": 25,
    "volume_fit": 20,
    "burned_signal": 20,
    "mens_jeans_core": 15,
    "segment_fit": 10,
    "verified_contact": 10,
}

# Domains we never treat as a brand (marketplaces, social, directories).
DOMAIN_BLOCKLIST = {
    "amazon.com", "ebay.com", "walmart.com", "target.com", "etsy.com",
    "facebook.com", "instagram.com", "pinterest.com", "youtube.com", "reddit.com",
    "linkedin.com", "tiktok.com", "twitter.com", "x.com", "wikipedia.org",
    "yelp.com", "trustpilot.com", "alibaba.com", "aliexpress.com", "indeed.com",
    "glassdoor.com", "forbes.com", "gq.com", "esquire.com", "levi.com", "gap.com",
    "macys.com", "nordstrom.com", "kohls.com", "jcpenney.com", "shopify.com",
    # retailers and marketplaces seen in results
    "zappos.com", "bloomingdales.com", "saksfifthavenue.com", "dillards.com", "huckberry.com",
    "mrporter.com", "ssense.com", "asos.com", "revolve.com", "farfetch.com", "boot barn.com",
    "bootbarn.com", "sheplers.com", "cavenders.com", "tractorsupply.com", "duluthtrading.com",
    "costco.com", "samsclub.com", "uniqlo.com", "hm.com", "zara.com", "ae.com", "bestbuy.com",
    # media, reviews, listicles
    "heddels.com", "denimhunters.com", "menshealth.com", "nytimes.com", "businessinsider.com",
    "insider.com", "bestproducts.com", "buzzfeed.com", "cnn.com", "usatoday.com", "wired.com",
    "theguardian.com", "goodhousekeeping.com", "realmenrealstyle.com", "permanentstyle.com",
    "putthison.com", "gearpatrol.com", "fashionbeans.com", "highsnobiety.com", "hypebeast.com",
    "quora.com", "medium.com", "substack.com", "google.com", "bing.com",
    "buckle.com", "countryoutfitter.com", "poshmark.com", "llbean.com", "thejeansite.com",
    "conejowesternwear.com", "mercari.com", "depop.com", "thredup.com", "grailed.com",
}


@dataclass
class Config:
    database_url: str = field(default_factory=lambda: _normalize_db(_env("DATABASE_URL", "sqlite:///abm.db")))
    anthropic_api_key: str = field(default_factory=lambda: _env("ANTHROPIC_API_KEY"))
    claude_model: str = field(default_factory=lambda: _env("CLAUDE_MODEL", "claude-haiku-5-5"))

    apify_token: str = field(default_factory=lambda: _env("APIFY_API_TOKEN"))
    actor_google_serp: str = field(default_factory=lambda: _env("APIFY_ACTOR_GOOGLE_SERP", "apify/google-search-scraper"))
    actor_website: str = field(default_factory=lambda: _env("APIFY_ACTOR_WEBSITE", "apify/website-content-crawler"))
    actor_amazon: str = field(default_factory=lambda: _env("APIFY_ACTOR_AMAZON"))
    actor_imports: str = field(default_factory=lambda: _env("APIFY_ACTOR_IMPORTS"))
    actor_reviews: str = field(default_factory=lambda: _env("APIFY_ACTOR_REVIEWS"))
    actor_jobs: str = field(default_factory=lambda: _env("APIFY_ACTOR_JOBS"))

    apollo_api_key: str = field(default_factory=lambda: _env("APOLLO_API_KEY"))

    millionverifier_key: str = field(default_factory=lambda: _env("MILLIONVERIFIER_API_KEY"))
    reoon_key: str = field(default_factory=lambda: _env("REOON_API_KEY"))
    verify_max_age_days: int = field(default_factory=lambda: int(_env("VERIFY_MAX_AGE_DAYS", "30")))

    # --- Week 2: writing, approval, sending ---
    writer_model: str = field(default_factory=lambda: _env("WRITER_MODEL", "claude-sonnet-5-5"))
    sender_name: str = field(default_factory=lambda: _env("SENDER_NAME"))
    sender_role: str = field(default_factory=lambda: _env("SENDER_ROLE", "ABM Denim"))
    sender_postal_address: str = field(default_factory=lambda: _env("SENDER_POSTAL_ADDRESS"))
    scarcity_enabled: bool = field(default_factory=lambda: _env("SCARCITY_ENABLED", "false").lower() == "true")

    sheet_id: str = field(default_factory=lambda: _env("ABM_SHEET_ID"))
    google_sa_b64: str = field(default_factory=lambda: _env("GOOGLE_SERVICE_ACCOUNT_B64"))
    google_sa_json: str = field(default_factory=lambda: _env("GOOGLE_SERVICE_ACCOUNT_JSON", "credentials/google_service_account.json"))

    instantly_api_key: str = field(default_factory=lambda: _env("INSTANTLY_API_KEY"))
    instantly_campaign_id: str = field(default_factory=lambda: _env("INSTANTLY_CAMPAIGN_ID"))
    # Launching (pushing leads into the live campaign) is OFF until explicitly enabled.
    email_auto_send: bool = field(default_factory=lambda: _env("EMAIL_AUTO_SEND", "false").lower() == "true")
    daily_launch_cap: int = field(default_factory=lambda: int(_env("DAILY_LAUNCH_CAP", "15")))
    max_contacts_per_account: int = field(default_factory=lambda: int(_env("MAX_CONTACTS_PER_ACCOUNT", "3")))
    # Days between starting sequences for two people at the same company.
    account_contact_gap_days: int = field(default_factory=lambda: int(_env("ACCOUNT_CONTACT_GAP_DAYS", "7")))
    # Catch-all emails: allowed only when Apollo also says "verified", at most this share of daily launches.
    allow_catchall: bool = field(default_factory=lambda: _env("ALLOW_CATCHALL", "true").lower() == "true")
    catchall_max_share: float = field(default_factory=lambda: float(_env("CATCHALL_MAX_SHARE", "0.2")))

    # --- Week 3: replies, bookings, reports ---
    calcom_webhook_secret: str = field(default_factory=lambda: _env("CALCOM_WEBHOOK_SECRET"))
    calcom_booking_link: str = field(default_factory=lambda: _env("CALCOM_BOOKING_LINK"))
    # Web dashboard login. Empty = dashboard is locked (fails closed).
    apify_max_run_usd: float = field(default_factory=lambda: float(_env("APIFY_MAX_RUN_USD", "2")))
    dashboard_password: str = field(default_factory=lambda: _env("DASHBOARD_PASSWORD"))
    instantly_webhook_secret: str = field(default_factory=lambda: _env("INSTANTLY_WEBHOOK_SECRET"))
    # Google Postmaster Tools (read-only). Refresh token comes from scripts/postmaster_auth.py.
    postmaster_client_id: str = field(default_factory=lambda: _env("POSTMASTER_CLIENT_ID"))
    postmaster_client_secret: str = field(default_factory=lambda: _env("POSTMASTER_CLIENT_SECRET"))
    postmaster_refresh_token: str = field(default_factory=lambda: _env("POSTMASTER_REFRESH_TOKEN"))

    # Self-healing / spend ceilings (audit 2026-12-22)
    pain_daily_cap: int = field(default_factory=lambda: int(_env("PAIN_DAILY_CAP", "60")))
    bounce_pause_rate: float = field(default_factory=lambda: float(_env("BOUNCE_PAUSE_RATE", "0.03")))
    bounce_min_sample: int = field(default_factory=lambda: int(_env("BOUNCE_MIN_SAMPLE", "20")))

    min_account_score: int = field(default_factory=lambda: int(_env("MIN_ACCOUNT_SCORE", "60")))
    alert_webhook_url: str = field(default_factory=lambda: _env("ALERT_WEBHOOK_URL"))
    timezone: str = field(default_factory=lambda: _env("TIMEZONE", "America/New_York"))


def _normalize_db(url: str) -> str:
    # Railway/Heroku style URLs use postgres://. Name the driver explicitly: SQLAlchemy 2.1
    # defaults plain postgresql:// to psycopg 3, but we ship psycopg2-binary.
    for prefix in ("postgres://", "postgresql://"):
        if url.startswith(prefix):
            return "postgresql+psycopg2://" + url[len(prefix):]
    return url


_cfg = None


def get_config() -> Config:
    global _cfg
    if _cfg is None:
        _cfg = Config()
    return _cfg
