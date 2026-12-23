"""Database backups: a portable, gzip-compressed JSON snapshot of every table.

  nightly job (03:30 server tz)  -> BACKUP_DIR/abm-YYYYmmdd-HHMM.json.gz, keeps BACKUP_KEEP newest
  dashboard > Health > Download backup -> the same snapshot, built on the fly, to your device
  scripts/restore_backup.py      -> loads a snapshot into an EMPTY database

JSON (not pg_dump) because it needs no extra binaries in the Railway image and restores into
Postgres or SQLite alike. Rows hold no API keys (those live only in env variables), but they do
hold contacts' names and emails: treat a backup file like the database itself.
"""
import gzip
import json
import logging
import os
from datetime import date, datetime
from pathlib import Path

from sqlalchemy import DateTime, inspect, text

from db import Base, get_engine, get_session

logger = logging.getLogger(__name__)
FORMAT = "abm-denim-backup/1"


def backup_dir() -> Path:
    return Path(os.getenv("BACKUP_DIR", "/data/backups" if os.path.isdir("/data") else ".tmp/backups"))


def _keep() -> int:
    return int(os.getenv("BACKUP_KEEP", "14"))


def _enc(v):
    if isinstance(v, (datetime, date)):
        return v.isoformat()
    raise TypeError(f"not serialisable: {type(v)}")


def snapshot() -> dict:
    """Every row of every table, in foreign-key order."""
    tables = {}
    counts = {}
    with get_session() as s:
        conn = s.connection()
        for t in Base.metadata.sorted_tables:
            rows = [dict(r._mapping) for r in conn.execute(t.select().order_by(*t.primary_key.columns))]
            tables[t.name] = rows
            counts[t.name] = len(rows)
    return {"format": FORMAT, "created_at": datetime.utcnow().isoformat(), "counts": counts, "tables": tables}


def to_bytes(snap: dict) -> bytes:
    return gzip.compress(json.dumps(snap, default=_enc, separators=(",", ":")).encode("utf-8"))


def write_backup(now: datetime | None = None) -> dict:
    now = now or datetime.utcnow()
    d = backup_dir()
    d.mkdir(parents=True, exist_ok=True)
    snap = snapshot()
    path = d / f"abm-{now:%Y%m%d-%H%M}.json.gz"
    tmp = path.with_suffix(".tmp")
    tmp.write_bytes(to_bytes(snap))
    tmp.replace(path)                                  # atomic: never a half-written backup
    old = sorted(d.glob("abm-*.json.gz"))[:-_keep()]
    for p in old:
        p.unlink(missing_ok=True)
    return {"file": path.name, "bytes": path.stat().st_size, "rows": sum(snap["counts"].values()),
            "pruned": len(old)}


def list_backups() -> list[Path]:
    d = backup_dir()
    return sorted(d.glob("abm-*.json.gz"), reverse=True) if d.is_dir() else []


def latest_backup_time() -> datetime | None:
    files = list_backups()
    return datetime.utcfromtimestamp(files[0].stat().st_mtime) if files else None


def load(raw: bytes) -> dict:
    snap = json.loads(gzip.decompress(raw))
    if snap.get("format") != FORMAT:
        raise ValueError(f"not an ABM Denim backup (format={snap.get('format')!r})")
    return snap


def restore(snap: dict, force: bool = False) -> dict:
    """Insert a snapshot into the current database. Refuses a non-empty database unless force."""
    eng = get_engine()
    Base.metadata.create_all(bind=eng)
    with eng.begin() as conn:
        existing = sum(conn.execute(text(f"SELECT COUNT(*) FROM {t.name}")).scalar() or 0
                       for t in Base.metadata.sorted_tables)
        if existing and not force:
            raise RuntimeError(f"target database already has {existing} rows; restore into an empty one")
        if force:
            for t in reversed(Base.metadata.sorted_tables):
                conn.execute(t.delete())
        done = {}
        for t in Base.metadata.sorted_tables:
            rows = snap["tables"].get(t.name, [])
            cols = {c.name: c for c in t.columns}
            clean = []
            for r in rows:
                row = {k: v for k, v in r.items() if k in cols}
                for k, v in row.items():
                    if v is not None and isinstance(cols[k].type, DateTime) and isinstance(v, str):
                        row[k] = datetime.fromisoformat(v)
                clean.append(row)
            if clean:
                conn.execute(t.insert(), clean)
            done[t.name] = len(clean)
        if eng.dialect.name == "postgresql":           # keep id sequences ahead of restored ids
            insp = inspect(conn)
            for t in Base.metadata.sorted_tables:
                pk = list(t.primary_key.columns)
                if len(pk) == 1 and pk[0].autoincrement is not False and str(pk[0].type) == "INTEGER" \
                        and insp.has_table(t.name):
                    conn.execute(text(f"SELECT setval(pg_get_serial_sequence('{t.name}', '{pk[0].name}'), "
                                      f"COALESCE((SELECT MAX({pk[0].name}) FROM {t.name}), 1))"))
    return done


def run() -> dict:
    """Scheduled entry point (wrapped by tracked() in main.AGENTS)."""
    return write_backup()
