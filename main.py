"""ABM Denim outbound system: always-on scheduler (runs on Railway, laptop off).

  python main.py --daemon       start the cron scheduler (Railway start command)
  python main.py --run <agent>    run one agent now (sourcer|pain|scorer|enricher|personalizer|approval|launch|linkedin|replies|report|health|healer|backup)
  python main.py --init-db      create tables
"""
import argparse
import logging
import os

from apscheduler.schedulers.blocking import BlockingScheduler
from apscheduler.triggers.cron import CronTrigger

from agents import (agent_01_sourcer, agent_02_pain, agent_03_scorer, agent_04_enricher,
                    agent_05_personalizer, agent_06_approval, agent_07_sender,
                    agent_08_replies, agent_09_report, agent_10_healer)
import backup
from agents.common import tracked
from config import get_config
from db import create_all_tables

AGENTS = {
    "sourcer": agent_01_sourcer.run,
    "pain": agent_02_pain.run,
    "scorer": agent_03_scorer.run,
    "enricher": agent_04_enricher.run,
    "personalizer": agent_05_personalizer.run,
    "approval": agent_06_approval.run,
    "launch": agent_07_sender.launch,
    "linkedin": agent_07_sender.linkedin_queue,
    "replies": agent_08_replies.process,
    "report": agent_09_report.weekly_report,
    "health": agent_09_report.health,
    "healer": agent_10_healer.run,
    "backup": tracked("11_backup")(backup.run),
}

# A job that starts late (scheduler thread busy) still runs within this window, and a backlog
# of missed runs collapses into one. A job missed while the process was DOWN is caught up by
# the healer instead (APScheduler keeps jobs in memory).
JOB_DEFAULTS = {"misfire_grace_time": 1800, "coalesce": True, "max_instances": 1}


def build_jobs(sched) -> None:
    """Register every cron job on a scheduler (shared by server.py and --daemon).

    Every trigger gets the scheduler's timezone explicitly: a bare CronTrigger(...) uses the
    server's local clock (UTC on Railway), not the scheduler's, which ran every daily job 5 hours
    early on US time until 2026-12-23."""
    def add(name: str, **cron) -> None:
        sched.add_job(AGENTS[name], CronTrigger(timezone=sched.timezone, **cron), id=name, **JOB_DEFAULTS)

    add("sourcer", hour=2, minute=0)
    add("pain", minute=10)
    add("scorer", minute=30)
    add("enricher", minute=45)
    add("personalizer", minute=50)
    add("approval", minute="*/10")
    add("replies", minute="*/5")
    # Launch only during US business hours; still a dry run unless EMAIL_AUTO_SEND=true.
    add("launch", day_of_week="mon-fri", hour="9-15", minute=5)
    add("linkedin", day_of_week="mon-fri", hour=8, minute=0)
    add("report", day_of_week="mon", hour=8, minute=30)
    add("health", hour="*/6", minute=15)
    add("healer", minute="20,50")
    add("backup", hour=3, minute=30)


def daemon() -> None:
    """Scheduler only (no webhooks). Production uses server.py instead."""
    tz = get_config().timezone
    sched = BlockingScheduler(timezone=tz)
    build_jobs(sched)
    logging.info("Scheduler started (%s)", tz)
    sched.start()


if __name__ == "__main__":
    logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"),
                        format="%(asctime)s | %(levelname)s | %(name)s | %(message)s")
    ap = argparse.ArgumentParser()
    ap.add_argument("--daemon", action="store_true")
    ap.add_argument("--init-db", action="store_true")
    ap.add_argument("--run", choices=AGENTS.keys())
    args = ap.parse_args()

    create_all_tables()
    if args.run:
        print(AGENTS[args.run]())
    elif args.daemon:
        daemon()
    elif args.init_db:
        print("Tables ready.")
    else:
        ap.print_help()
