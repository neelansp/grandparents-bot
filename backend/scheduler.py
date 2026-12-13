# This file decides WHEN the bot tries to book.
#
# Upace opens reservations exactly 5 days before class start, and popular
# classes fill within seconds, so arriving late means a waitlist spot.
#
# There are three moving parts:
#
#   1. Planner (every 30s): looks ahead for reservation windows about to
#      open and places, for each one:
#        * a login + clock check 60 seconds before,
#        * a connection re-warm 5 seconds before (one connection per class),
#        * the window job 2 seconds before.
#   2. Window job: claims and prepares every due class 2 seconds
#      early, waits until the exact instant the window opens on UPACE'S
#      clock, then sends every reservation, for every account, in parallel.
#      If Upace still says "too early", each request is retried every
#      100ms for up to 3 seconds.
#   3. Backstop poll (5s): catches anything the planner missed (the app
#      was down when the window opened, a class was selected seconds before
#      its window, a one-shot job failed to register).
#
# The timing used to come from the backstop poll alone. Because those ticks
# are not aligned to the window, that meant arriving 0-5 seconds late every
# time — measured at +3.9s to +5.0s in the logs. The window jobs replace that
# with an exact wake-up; the poll is now only a safety net.

import logging
import os
import threading
import time
from datetime import datetime, timedelta

from apscheduler.executors.pool import ThreadPoolExecutor
from apscheduler.schedulers.background import BackgroundScheduler

from booking import (
    EARLY_RETRY_SECONDS,
    VENUE_TIMEZONE,
    book_due_selections,
    count_due_selections,
    find_upcoming_windows,
    fire_attempts,
    get_fire_skew,
    prepare_due_attempts,
    prewarm_accounts,
    release_stale_claims,
)
from upace import warm_connection_pool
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

# How long before the window to open one fresh connection per class. Servers
# often close connections that sit idle for about a minute, so the ones
# opened by the 60-second pre-warm may be gone by the time we need them.
REWARM_SECONDS = float(os.getenv("REWARM_SECONDS", "5"))

# How long before the window to do the database work (find, claim, snapshot)
# so none of it happens after the window opens.
PREPARE_SECONDS = float(os.getenv("PREPARE_SECONDS", "2"))

# Optional: send this many milliseconds before the corrected opening time,
# to cover the time the request spends travelling to Upace. Safe because an
# early answer is retried, but off by default.
FIRE_LEAD_MS = float(os.getenv("FIRE_LEAD_MS", "0"))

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


def window_fire_time(moment):
    """The local (NAS clock) time to send requests for a window.

    Upace opens the window when ITS clock reads `moment`. Its clock reads
    local time + skew, so that happens when our clock reads moment - skew.
    The low end of the measured skew is used so the request is never early.
    """
    return moment - timedelta(seconds=get_fire_skew() + FIRE_LEAD_MS / 1000.0)


def _sleep_until(target):
    """Wait until `target` (a timezone-aware datetime) as precisely as we can.

    time.sleep can oversleep by a few milliseconds, so it handles the bulk
    of the wait and the last ~15ms is a tight loop on the monotonic clock.
    """
    remaining = (target - datetime.now(tz=VENUE_TIMEZONE)).total_seconds()
    if remaining <= 0:
        return

    deadline = time.monotonic() + remaining
    while True:
        left = deadline - time.monotonic()
        if left <= 0:
            return
        if left > 0.02:
            time.sleep(left - 0.015)
        else:
            time.sleep(0)


# Windows whose job has already started, so the planner does not place the
# same job again while it is waiting for the opening instant.
_started_windows = set()
_started_windows_lock = threading.Lock()


def book_reservation_window(moment):
    """Prepare just before a window opens, then fire at the exact instant."""
    stamp = moment.strftime("%Y%m%dT%H%M%S")
    with _started_windows_lock:
        if stamp in _started_windows:
            return
        _started_windows.add(stamp)

    def work(db):
        attempts, claimed_ids = prepare_due_attempts(db, as_of=moment)
        if not attempts:
            return []

        fire_at = window_fire_time(moment)
        logger.info(
            "Window %s: %d reservation(s) prepared, sending at %s (clock correction %+.3fs)",
            moment.strftime("%H:%M:%S"),
            len(attempts),
            fire_at.strftime("%H:%M:%S.%f")[:-3],
            -get_fire_skew(),
        )

        _sleep_until(fire_at)

        sent = datetime.now(tz=VENUE_TIMEZONE)
        logger.info(
            "Window %s: sending %.3fs after the corrected opening time",
            moment.strftime("%H:%M:%S"),
            (sent - fire_at).total_seconds(),
        )
        return fire_attempts(db, attempts, claimed_ids, retry_seconds=EARLY_RETRY_SECONDS)

    results = _run_with_session(work, "Window booking")
    if results:
        logger.info("Window %s: %d reservation(s) attempted", moment.strftime("%H:%M:%S"), len(results))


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

            # Already running (waiting for the opening instant): leave it be.
            with _started_windows_lock:
                if stamp in _started_windows:
                    continue

            fire_at = window_fire_time(moment)

            # replace_existing makes this idempotent: the planner re-runs
            # every 30 seconds and simply re-asserts the same jobs. A
            # run_date that has just passed still runs right away, thanks to
            # the misfire grace time.
            _scheduler.add_job(
                book_reservation_window,
                "date",
                run_date=fire_at - timedelta(seconds=PREPARE_SECONDS),
                args=[moment],
                id=f"book-window-{stamp}",
                replace_existing=True,
                misfire_grace_time=MISFIRE_GRACE_SECONDS,
            )

            login_at = fire_at - timedelta(seconds=PREWARM_SECONDS)
            if login_at > now:
                _scheduler.add_job(
                    prewarm_for_window,
                    "date",
                    run_date=login_at,
                    id=f"warm-window-{stamp}",
                    replace_existing=True,
                    misfire_grace_time=PREWARM_SECONDS,
                )

            rewarm_at = fire_at - timedelta(seconds=REWARM_SECONDS)
            if rewarm_at > now:
                _scheduler.add_job(
                    rewarm_connections_for_window,
                    "date",
                    run_date=rewarm_at,
                    args=[moment],
                    id=f"rewarm-window-{stamp}",
                    replace_existing=True,
                    # APScheduler wants a whole number of seconds here.
                    misfire_grace_time=max(1, int(REWARM_SECONDS)),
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


def rewarm_connections_for_window(moment):
    """Open one fresh connection per class a few seconds before a window."""
    def work(db):
        needed = count_due_selections(db, moment)
        if needed < 1:
            return 0
        opened = warm_connection_pool(needed)
        logger.info(
            "Window %s: %d of %d connection(s) warmed",
            moment.strftime("%H:%M:%S"), opened, needed,
        )
        return opened

    _run_with_session(work, "Connection re-warm")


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
        "Scheduler started: login %ds ahead, re-warm %.0fs ahead, prepare %.0fs ahead, "
        "%ds backstop poll, planner every %ds",
        PREWARM_SECONDS,
        REWARM_SECONDS,
        PREPARE_SECONDS,
        SCAN_INTERVAL_SECONDS,
        PLANNER_INTERVAL_SECONDS,
    )
    logger.info(
        "Housekeeping active — selections and history older than %d days are pruned daily",
        RETENTION_DAYS,
    )
    return _scheduler
