# This file decides WHEN the bot tries to book.
#
# Upace opens reservations exactly 5 days before class start, and popular
# classes fill within seconds, so arriving late means a waitlist spot.
#
# There are three moving parts:
#
#   1. Planner (every 30s)  — looks ahead for reservation windows about to
#      open and places a one-shot job at that exact instant, plus a pre-warm
#      job 60 seconds earlier.
#   2. Window job (exact)   — fires at the instant the window opens and
#      reserves every due class, for every account, in parallel.
#   3. Backstop poll (5s)   — catches anything the planner missed (the app
#      was down when the window opened, a class was selected seconds before
#      its window, a one-shot job failed to register).
#
# The timing used to come from the backstop poll alone. Because those ticks
# are not aligned to the window, that meant arriving 0-5 seconds late every
# time — measured at +3.9s to +5.0s in the logs. The window jobs replace that
# with an exact wake-up; the poll is now only a safety net.

import logging
import os
from datetime import datetime, timedelta

from apscheduler.executors.pool import ThreadPoolExecutor
from apscheduler.schedulers.background import BackgroundScheduler

from booking import (
    VENUE_TIMEZONE,
    book_due_selections,
    find_upcoming_windows,
    prewarm_accounts,
    release_stale_claims,
)
from database import SessionLocal
from maintenance import RETENTION_DAYS, run_maintenance


logger = logging.getLogger(__name__)

# Timezone name (not the ZoneInfo object) — APScheduler resolves the string
# itself, which works across both the 3.10 and 3.11 releases.
VENUE_TIMEZONE_NAME = os.getenv("VENUE_TIMEZONE", "America/New_York")

# Safety net only. Booking timing no longer depends on this interval, so it
# exists purely to notice windows the planner never got to place a job for.
SCAN_INTERVAL_SECONDS = int(os.getenv("SCAN_INTERVAL_SECONDS", "5"))

# How often to look for windows that are about to open, and how far ahead to
# look. Any window opening more than one planner interval away gets an exact
# job; anything closer than that is handled by the backstop poll.
PLANNER_INTERVAL_SECONDS = int(os.getenv("PLANNER_INTERVAL_SECONDS", "30"))
PLANNER_LOOKAHEAD_MINUTES = int(os.getenv("PLANNER_LOOKAHEAD_MINUTES", "15"))

# How long before a window to log in and open a TLS connection. This is the
# work that used to happen *inside* the race.
PREWARM_SECONDS = int(os.getenv("PREWARM_SECONDS", "60"))

# Periodic re-login so keys never go stale between windows.
KEEPALIVE_MINUTES = int(os.getenv("KEEPALIVE_MINUTES", "30"))

# How often to prune old selections and booking history. Daily, so the
# rolling RETENTION_DAYS window in maintenance.py actually moves.
MAINTENANCE_INTERVAL_HOURS = 24

# A late job is still worth running — better a few seconds behind than not at
# all — so jobs are given a generous grace period rather than being dropped.
MISFIRE_GRACE_SECONDS = 300


_scheduler = None


def _run_with_session(work, label):
    """Run a unit of work with its own database session.

    Every job gets a fresh session: SQLAlchemy sessions are not safe to share
    across threads, and these jobs can overlap.
    """
    db = SessionLocal()
    try:
        return work(db)
    except Exception as exc:
        logger.error("%s failed: %s", label, exc)
        return None
    finally:
        db.close()


# --- The three booking jobs ----------------------------------------------


def book_reservation_window(moment=None):
    """Fire at the exact instant a reservation window opens."""
    started = datetime.now(tz=VENUE_TIMEZONE)
    if moment is not None:
        lag = (started - moment).total_seconds()
        logger.info("Window %s opened — starting %.3fs after", moment.strftime("%H:%M:%S"), lag)

    results = _run_with_session(book_due_selections, "Window booking")
    if results:
        logger.info("Window %s: %d reservation(s) attempted", moment, len(results))


def scan_and_book_due_classes():
    """Backstop: catch any due class the exact-moment jobs did not handle."""
    _run_with_session(book_due_selections, "Backstop booking")


def plan_reservation_windows():
    """Place an exact job (and a pre-warm job) for each upcoming window."""
    if _scheduler is None:
        return

    def plan(db):
        now = datetime.now(tz=VENUE_TIMEZONE)
        for moment in find_upcoming_windows(db, PLANNER_LOOKAHEAD_MINUTES):
            stamp = moment.strftime("%Y%m%dT%H%M%S")

            # replace_existing makes this idempotent — the planner re-runs
            # every 30 seconds and simply re-asserts the same jobs.
            _scheduler.add_job(
                book_reservation_window,
                "date",
                run_date=moment,
                args=[moment],
                id=f"book-window-{stamp}",
                replace_existing=True,
                misfire_grace_time=MISFIRE_GRACE_SECONDS,
            )

            warm_at = moment - timedelta(seconds=PREWARM_SECONDS)
            if warm_at > now:
                _scheduler.add_job(
                    prewarm_for_window,
                    "date",
                    run_date=warm_at,
                    id=f"warm-window-{stamp}",
                    replace_existing=True,
                    misfire_grace_time=PREWARM_SECONDS,
                )
        return None

    _run_with_session(plan, "Window planning")


# --- Keeping the connection and the keys warm -----------------------------


def prewarm_for_window():
    """Log everyone in and open a TLS connection, just before a window."""
    _run_with_session(
        lambda db: prewarm_accounts(db, force=True),
        "Window pre-warm",
    )


def keepalive_logins():
    """Periodic re-login so an idle key is never the reason we are slow."""
    _run_with_session(lambda db: prewarm_accounts(db, force=True), "Keepalive login")


# --- Housekeeping ---------------------------------------------------------


def run_housekeeping():
    """Prune selections and booking history older than RETENTION_DAYS."""
    _run_with_session(run_maintenance, "Housekeeping")


def start_scheduler():
    """Start the background scheduler when the app boots."""
    global _scheduler

    # A dedicated pool so an exact-moment window job never waits behind the
    # poll, the planner, or a housekeeping run.
    _scheduler = BackgroundScheduler(
        executors={"default": ThreadPoolExecutor(20)},
        timezone=VENUE_TIMEZONE_NAME,
        job_defaults={
            "coalesce": True,
            "max_instances": 1,
            "misfire_grace_time": MISFIRE_GRACE_SECONDS,
        },
    )

    _scheduler.add_job(
        plan_reservation_windows,
        "interval",
        seconds=PLANNER_INTERVAL_SECONDS,
        id="plan_windows",
        replace_existing=True,
    )
    _scheduler.add_job(
        scan_and_book_due_classes,
        "interval",
        seconds=SCAN_INTERVAL_SECONDS,
        id="scan_due_classes",
        replace_existing=True,
    )
    _scheduler.add_job(
        keepalive_logins,
        "interval",
        minutes=KEEPALIVE_MINUTES,
        id="keepalive_logins",
        replace_existing=True,
    )
    _scheduler.add_job(
        run_housekeeping,
        "interval",
        hours=MAINTENANCE_INTERVAL_HOURS,
        id="prune_old_records",
        replace_existing=True,
    )

    _scheduler.start()

    # Anything left mid-booking by a crash or restart goes back in the queue.
    _run_with_session(release_stale_claims, "Stale claim release")

    # Housekeeping and a first login now, rather than waiting for the first
    # interval tick, then place jobs for any window already in range.
    run_housekeeping()
    keepalive_logins()
    plan_reservation_windows()

    logger.info(
        "Scheduler started — exact jobs at each window, pre-warm %ds ahead, "
        "%ds backstop poll, planner every %ds",
        PREWARM_SECONDS,
        SCAN_INTERVAL_SECONDS,
        PLANNER_INTERVAL_SECONDS,
    )
    logger.info(
        "Housekeeping active — selections and history older than %d days are pruned daily",
        RETENTION_DAYS,
    )
    return _scheduler
