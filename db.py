"""Database layer: engine, models, and the send-gate query.

Tables: accounts (brands), contacts (people + verified emails), agent_runs (health).
"""
from contextlib import contextmanager
from datetime import datetime, timedelta

from sqlalchemy import (JSON, Boolean, DateTime, Float, ForeignKey, Integer, String,
                        Text, create_engine, event)
from sqlalchemy.orm import (DeclarativeBase, Mapped, mapped_column, relationship,
                            sessionmaker)

from config import get_config


class Base(DeclarativeBase):
    pass


class Account(Base):
    __tablename__ = "accounts"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    domain: Mapped[str] = mapped_column(String(255), unique=True, index=True)
    name: Mapped[str | None] = mapped_column(String(255))
    source: Mapped[str] = mapped_column(String(40))          # google|amazon|imports|show|apollo
    sources_seen: Mapped[list] = mapped_column(JSON, default=list)

    # Facts (filled by sourcer / pain detector)
    imports_denim_offshore: Mapped[bool] = mapped_column(Boolean, default=False)
    import_origins: Mapped[list] = mapped_column(JSON, default=list)   # e.g. ["China","Bangladesh"]
    est_pcs_per_run: Mapped[int | None] = mapped_column(Integer)
    est_revenue_usd: Mapped[int | None] = mapped_column(Integer)
    employees: Mapped[int | None] = mapped_column(Integer)
    mens_jeans_core: Mapped[bool | None] = mapped_column(Boolean)
    segment: Mapped[str | None] = mapped_column(String(30))            # catalogue|volume|growing_dtc
    burned_signals: Mapped[list] = mapped_column(JSON, default=list)  # [{type, evidence}]
    disqualifiers: Mapped[list] = mapped_column(JSON, default=list)
    site_summary: Mapped[str | None] = mapped_column(Text)

    # Company profile from Apollo (search rows + the organization block of every people/match).
    # Kept whole in apollo_raw; the columns below are the fields the dashboard filters/sorts on.
    apollo_org_id: Mapped[str | None] = mapped_column(String(100))
    industry: Mapped[str | None] = mapped_column(String(120), index=True)
    keywords: Mapped[list | None] = mapped_column(JSON)
    description: Mapped[str | None] = mapped_column(Text)
    city: Mapped[str | None] = mapped_column(String(120))
    state: Mapped[str | None] = mapped_column(String(80), index=True)
    country: Mapped[str | None] = mapped_column(String(80))
    phone: Mapped[str | None] = mapped_column(String(60))
    founded_year: Mapped[int | None] = mapped_column(Integer)
    logo_url: Mapped[str | None] = mapped_column(String(500))
    links: Mapped[dict | None] = mapped_column(JSON)          # {website, linkedin, twitter, facebook, ...}
    apollo_raw: Mapped[dict | None] = mapped_column(JSON)
    apollo_synced_at: Mapped[datetime | None] = mapped_column(DateTime)

    # Pipeline state
    status: Mapped[str] = mapped_column(String(20), default="new", index=True)
    # new -> analysed -> scored -> qualified | rejected -> enriched
    score: Mapped[int | None] = mapped_column(Integer)
    score_breakdown: Mapped[dict | None] = mapped_column(JSON)
    # Retry counters (self-healing): an account that keeps failing is parked, not retried forever.
    pain_attempts: Mapped[int | None] = mapped_column(Integer, default=0)
    enrich_attempts: Mapped[int | None] = mapped_column(Integer, default=0)
    last_error: Mapped[str | None] = mapped_column(String(300))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow,
                                                 onupdate=datetime.utcnow)

    contacts: Mapped[list["Contact"]] = relationship(back_populates="account")


class Contact(Base):
    __tablename__ = "contacts"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("accounts.id"), index=True)
    name: Mapped[str | None] = mapped_column(String(255))
    title: Mapped[str | None] = mapped_column(String(255))
    persona: Mapped[str | None] = mapped_column(String(20))            # founder|sourcing|buyer
    email: Mapped[str | None] = mapped_column(String(255), index=True)
    linkedin_url: Mapped[str | None] = mapped_column(String(500))
    apollo_id: Mapped[str | None] = mapped_column(String(100))
    apollo_email_status: Mapped[str | None] = mapped_column(String(30))   # Apollo's own verdict, e.g. verified
    # Person profile from Apollo (kept whole in apollo_raw)
    seniority: Mapped[str | None] = mapped_column(String(40))
    departments: Mapped[list | None] = mapped_column(JSON)
    headline: Mapped[str | None] = mapped_column(String(300))
    city: Mapped[str | None] = mapped_column(String(120))
    state: Mapped[str | None] = mapped_column(String(80))
    country: Mapped[str | None] = mapped_column(String(80))
    photo_url: Mapped[str | None] = mapped_column(String(500))
    links: Mapped[dict | None] = mapped_column(JSON)          # {linkedin, twitter, facebook, github}
    apollo_raw: Mapped[dict | None] = mapped_column(JSON)

    # Verification gate (see integrations/verifier.py)
    verify_status: Mapped[str | None] = mapped_column(String(20))      # valid|catch_all|invalid|risky|unknown
    verify_provider: Mapped[str | None] = mapped_column(String(30))
    verified_at: Mapped[datetime | None] = mapped_column(DateTime)
    # Provider errors (out of credits, timeouts) leave verified_at empty so the email is
    # re-checked next run; after VERIFY_MAX_ATTEMPTS it is parked as `unknown`.
    verify_attempts: Mapped[int | None] = mapped_column(Integer, default=0)

    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    account: Mapped[Account] = relationship(back_populates="contacts")


class Sequence(Base):
    """One personalised outreach sequence per contact.

    steps / final_steps are flat dicts:
      subject_1, body_1..body_4 (emails D1/D4/D9/D16), li_connect, li_dm
    state: pending -> approved | rejected -> launched   (lint_failed = never reaches the sheet)
    """
    __tablename__ = "sequences"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    contact_id: Mapped[int] = mapped_column(ForeignKey("contacts.id"), unique=True, index=True)
    angle: Mapped[str | None] = mapped_column(String(30))
    steps: Mapped[dict] = mapped_column(JSON)
    final_steps: Mapped[dict | None] = mapped_column(JSON)
    lint_issues: Mapped[list] = mapped_column(JSON, default=list)
    state: Mapped[str] = mapped_column(String(20), default="pending", index=True)
    sheet_pushed: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime)
    launched_at: Mapped[datetime | None] = mapped_column(DateTime)

    contact: Mapped[Contact] = relationship()


class LinkedInTask(Base):
    """Daily manual LinkedIn to-do (semi-auto: the system writes, a human sends)."""
    __tablename__ = "linkedin_tasks"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    contact_id: Mapped[int] = mapped_column(ForeignKey("contacts.id"), index=True)
    kind: Mapped[str] = mapped_column(String(10))            # connect | dm
    due_date: Mapped[datetime] = mapped_column(DateTime, index=True)
    text: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(10), default="pending")   # pending | done
    sheet_pushed: Mapped[bool] = mapped_column(Boolean, default=False)

    contact: Mapped[Contact] = relationship()


class Suppression(Base):
    """Never contact: unsubscribes, bounces, 'not interested', competitors. Email or domain."""
    __tablename__ = "suppressions"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    value: Mapped[str] = mapped_column(String(255), unique=True, index=True)   # email or domain
    reason: Mapped[str | None] = mapped_column(String(60))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class Reply(Base):
    """Inbound reply (or bounce / unsubscribe event) from Instantly.

    state: new -> processed (classified, actioned, posted to sheet) -> handled (human done)
           new -> needs_human (classification failed 3x)
    """
    __tablename__ = "replies"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    event_id: Mapped[str] = mapped_column(String(80), unique=True, index=True)   # idempotency
    contact_id: Mapped[int | None] = mapped_column(ForeignKey("contacts.id"), index=True)
    email: Mapped[str] = mapped_column(String(255), index=True)
    kind: Mapped[str] = mapped_column(String(12), default="reply")      # reply | bounce | unsubscribe
    received_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)
    text: Mapped[str | None] = mapped_column(Text)
    category: Mapped[str | None] = mapped_column(String(20), index=True)
    summary: Mapped[str | None] = mapped_column(Text)
    suggested_reply: Mapped[str | None] = mapped_column(Text)
    draft_note: Mapped[str | None] = mapped_column(String(300))
    state: Mapped[str] = mapped_column(String(15), default="new", index=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    sheet_pushed: Mapped[bool] = mapped_column(Boolean, default=False)


class Booking(Base):
    """A Cal.com booking = the system's single success metric."""
    __tablename__ = "bookings"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    uid: Mapped[str] = mapped_column(String(80), unique=True, index=True)
    contact_id: Mapped[int | None] = mapped_column(ForeignKey("contacts.id"), index=True)
    attendee_email: Mapped[str | None] = mapped_column(String(255))
    attendee_name: Mapped[str | None] = mapped_column(String(255))
    start_time: Mapped[datetime | None] = mapped_column(DateTime)
    status: Mapped[str] = mapped_column(String(15), default="booked")   # booked | cancelled
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class Incident(Base):
    """Self-healing log: every problem the system noticed, what it did about it, and whether a
    human was told. One row per problem (kind + subject); repeats bump `count`.

    status: auto_fixed (handled, logged for reference) | open (needs a human) | resolved
    severity: info | warn | critical
    """
    __tablename__ = "incidents"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    kind: Mapped[str] = mapped_column(String(40), index=True)
    subject: Mapped[str] = mapped_column(String(160), default="")
    severity: Mapped[str] = mapped_column(String(10), default="info")
    status: Mapped[str] = mapped_column(String(12), default="auto_fixed", index=True)
    detail: Mapped[str | None] = mapped_column(Text)
    action: Mapped[str | None] = mapped_column(Text)               # what the system did
    count: Mapped[int] = mapped_column(Integer, default=1)
    first_seen: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)
    last_seen: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)
    escalated_at: Mapped[datetime | None] = mapped_column(DateTime)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime)
    resolution: Mapped[str | None] = mapped_column(String(300))


class AgentRun(Base):
    __tablename__ = "agent_runs"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    agent: Mapped[str] = mapped_column(String(40), index=True)
    started_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime)
    ok: Mapped[bool] = mapped_column(Boolean, default=False)
    stats: Mapped[dict | None] = mapped_column(JSON)
    error: Mapped[str | None] = mapped_column(Text)


_engine = None
_Session = None


def get_engine():
    global _engine
    if _engine is None:
        url = get_config().database_url
        if url.startswith("sqlite"):
            kwargs = {"connect_args": {"check_same_thread": False, "timeout": 30}}
            if ":memory:" in url or url.rstrip("/").endswith("sqlite:"):
                from sqlalchemy.pool import StaticPool    # one shared connection (tests / HTTP threads)
                kwargs["poolclass"] = StaticPool
            _engine = create_engine(url, **kwargs)

            @event.listens_for(_engine, "connect")
            def _pragmas(conn, _):
                cur = conn.cursor()
                cur.execute("PRAGMA journal_mode=WAL")
                cur.execute("PRAGMA busy_timeout=30000")
                cur.close()
        else:
            _engine = create_engine(url, pool_pre_ping=True, pool_size=5, max_overflow=10)
    return _engine


@contextmanager
def get_session():
    global _Session
    if _Session is None:
        _Session = sessionmaker(bind=get_engine(), autoflush=False, expire_on_commit=False)
    s = _Session()
    try:
        yield s
        s.commit()
    except Exception:
        s.rollback()
        raise
    finally:
        s.close()


class KV(Base):
    """Small key/value store for job state (e.g. which Apollo page to fetch next)."""
    __tablename__ = "kv"
    key: Mapped[str] = mapped_column(String(80), primary_key=True)
    value: Mapped[str | None] = mapped_column(Text)


def kv_get(s, key: str, default: str = "") -> str:
    row = s.get(KV, key)
    return row.value if row and row.value is not None else default


def kv_set(s, key: str, value: str) -> None:
    row = s.get(KV, key)
    if row:
        row.value = value
    else:
        s.add(KV(key=key, value=value))
        s.flush()


def kv_delete(s, key: str) -> None:
    row = s.get(KV, key)
    if row:
        s.delete(row)


def create_all_tables():
    Base.metadata.create_all(bind=get_engine())
    _add_missing_columns()


def _add_missing_columns():
    """create_all never alters existing tables: add columns introduced after a table was made."""
    from sqlalchemy import inspect, text
    eng = get_engine()
    insp = inspect(eng)
    for table in Base.metadata.sorted_tables:
        if not insp.has_table(table.name):
            continue
        have = {c["name"] for c in insp.get_columns(table.name)}
        for col in table.columns:
            if col.name not in have and col.nullable:
                with eng.begin() as conn:
                    conn.execute(text(f'ALTER TABLE {table.name} ADD COLUMN {col.name} '
                                      f'{col.type.compile(dialect=eng.dialect)}'))


def is_catch_all_sendable(c: Contact) -> bool:
    """Catch-all domain accept every address, so no verifier can confirm the mailbox. We allow
    one only when the verifier saw it as catch_all AND Apollo independently marks it verified.
    Volume is capped in the sender (CATCHALL_MAX_SHARE of the daily launches)."""
    return (get_config().allow_catchall and c.verify_status == "catch_all"
            and (c.apollo_email_status or "").lower() == "verified")


def is_sendable(c: Contact, now: datetime | None = None) -> bool:
    """THE send gate. A contact may be emailed only if its email was verified `valid`
    (or is an Apollo-verified catch-all, see is_catch_all_sendable) within VERIFY_MAX_AGE_DAYS.
    The sender agent must call this; there is no other path to an email send."""
    now = now or datetime.utcnow()
    if not c.email or not c.verified_at:
        return False
    if c.verify_status != "valid" and not is_catch_all_sendable(c):
        return False
    return now - c.verified_at <= timedelta(days=get_config().verify_max_age_days)
