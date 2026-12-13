# Housekeeping so the app's two "lists" don't grow forever.
#
# Two things pile up over time:
#   1. selected_classes — every class anyone ever picked stays in the table,
#      so the Selected Classes list on the review page keeps getting longer.
#   2. booking_history  — one row per booking attempt, forever.
#
# Both are pruned on a rolling window: anything older than RETENTION_DAYS
# is deleted. This is a *rolling* clear, not a "wipe everything every other
# Sunday" — a hard wipe would also delete upcoming classes that haven't
# been auto-booked yet, which would silently stop the bot from booking them.
#
# Only rows in the PAST are ever removed. A class you picked for next week
# is never touched, no matter how long ago you picked it.
#
# The scheduler calls run_maintenance() once at startup and then once a day.

import logging
import os
from datetime import datetime, timedelta

from database import BookingHistory, SelectedClass


logger = logging.getLogger(__name__)


# How much history to keep. Two weeks by default — override with the
# RETENTION_DAYS env var if you want a longer or shorter window.
RETENTION_DAYS = int(os.getenv("RETENTION_DAYS", "14"))


def _selection_cutoff_day(now=None):
    """The oldest class date we keep, as a 'YYYY-MM-DD' string.

    SelectedClass.day is stored as text in 'YYYY-MM-DD' form, so a plain
    string comparison is also a correct date comparison.
    """
    today = (now or datetime.now()).date()
    return (today - timedelta(days=RETENTION_DAYS)).isoformat()


def purge_old_selections(db, now=None):
    """Delete selections for classes that happened more than RETENTION_DAYS ago.

    Returns the number of rows removed.
    """
    cutoff = _selection_cutoff_day(now)
    removed = db.query(SelectedClass).filter(
        SelectedClass.day.isnot(None),
        SelectedClass.day != "",
        SelectedClass.day < cutoff,
    ).delete(synchronize_session=False)
    return removed


def purge_old_booking_history(db, now=None):
    """Delete booking_history rows older than RETENTION_DAYS.

    booking_date is written with datetime.utcnow(), so the cutoff is in UTC.
    Returns the number of rows removed.
    """
    cutoff = (now or datetime.utcnow()) - timedelta(days=RETENTION_DAYS)
    removed = db.query(BookingHistory).filter(
        BookingHistory.booking_date < cutoff,
    ).delete(synchronize_session=False)
    return removed


def run_maintenance(db):
    """Prune both tables. Returns a {'selections': n, 'history': n} summary."""
    summary = {"selections": 0, "history": 0}
    try:
        summary["selections"] = purge_old_selections(db)
        summary["history"] = purge_old_booking_history(db)
        db.commit()
    except Exception as exc:
        db.rollback()
        logger.error("Maintenance purge failed: %s", exc)
        return summary

    if summary["selections"] or summary["history"]:
        logger.info(
            "Maintenance: removed %d selection(s) and %d history row(s) "
            "older than %d days",
            summary["selections"],
            summary["history"],
            RETENTION_DAYS,
        )
    return summary
