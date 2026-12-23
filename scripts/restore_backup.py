"""Restore an ABM Denim backup (.json.gz) into a database.

  python scripts/restore_backup.py --file abm-20270105-0330.json.gz --database-url postgresql://...
  add --force to WIPE a non-empty database first (asks you to type YES)

Restore into a NEW, empty database (e.g. a fresh Railway Postgres), check it, then point the
web service's DATABASE_URL at it. Never restore over the live database unless you mean it.
"""
import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--file", required=True)
    ap.add_argument("--database-url", required=True)
    ap.add_argument("--force", action="store_true")
    a = ap.parse_args()
    os.environ["DATABASE_URL"] = a.database_url
    import backup                                     # noqa: E402  (reads DATABASE_URL on first use)
    snap = backup.load(open(a.file, "rb").read())
    print(f"Backup from {snap['created_at']} UTC: {sum(snap['counts'].values())} rows")
    if a.force and input("This deletes every row in the target database. Type YES: ") != "YES":
        sys.exit("Cancelled.")
    print(backup.restore(snap, force=a.force))
