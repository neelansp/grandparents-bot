# This file is where the "book a class" logic lives.
#
# The routes (routes/classes.py) and the scheduler (scheduler.py) both call
# into this file. That way the rules for "when is a class due?" and "how do
# we log into Upace?" only live in one place.

import logging

import os
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from database import Account, BookingHistory, SelectedClass
from upace import UpaceClient, warm_connection_pool


logger = logging.getLogger(__name__)

# Dedicated logger for booking outcomes. This one writes to the
# bookings file (configured in main.py) so the file only ever contains
# one line per booking attempt — easy to scan.
booking_log = logging.getLogger("bookings")


# Upace opens reservations exactly 5 days before class start.
RESERVATION_LEAD_DAYS = 5

# The venue's timezone. Class times from Upace are in this timezone, so we
# pin our calculations to it instead of trusting the host system's clock.
# ZoneInfo handles DST automatically. Override via VENUE_TIMEZONE env var.
VENUE_TIMEZONE = ZoneInfo(os.getenv("VENUE_TIMEZONE", "America/New_York"))

# The different time formats Upace might send us.
TIME_FORMATS = ["%H:%M:%S", "%H:%M", "%I:%M %p", "%I:%M:%S %p"]

# How many reservations may be in flight at once. Every account and every
# class fires concurrently, so this is the ceiling on the whole burst — two
# grandparents with five classes each is ten simultaneous calls.
BOOKING_MAX_WORKERS = int(os.getenv("BOOKING_MAX_WORKERS", "16"))

# Marker status for a selection whose reservation call is in flight. Claiming
# a row before booking it is what stops the exact-moment job and the backstop
# poll from both reserving the same class (which is where the "You have
# already made this reservation!" errors in the log came from).
CLAIMED_STATUS = "booking"


def parse_class_datetime(day, time):
    """Turn a day + time string into a timezone-aware datetime in the venue's local time.

    Returns None if unparseable. The result carries VENUE_TIMEZONE so comparisons
    against the current time are correct regardless of the host system's clock.
    """
    if not day or not time:
        return None

    for fmt in TIME_FORMATS:
        try:
            naive = datetime.strptime(f"{day.strip()} {time.strip()}", f"%Y-%m-%d {fmt}")
            return naive.replace(tzinfo=VENUE_TIMEZONE)
        except ValueError:
            continue
    return None


def compute_reservation_open_at(day, time):
    """Return the moment when Upace opens reservations for this class (T - 5 days).

    We subtract 5 *calendar days* in venue local time, not 5 * 24 hours of absolute
    time. This matters across DST transitions: a class at 8:30 AM EDT booked from
    a window that opens 5 days earlier in EST should open at 8:30 AM EST, not at
    7:30 or 9:30. Doing the math with the timezone stripped gives wall-clock
    subtraction; re-attaching VENUE_TIMEZONE then resolves the correct UTC offset
    for that calendar date.
    """
    class_dt = parse_class_datetime(day, time)
    if class_dt is None:
        return None
    naive_open = class_dt.replace(tzinfo=None) - timedelta(days=RESERVATION_LEAD_DAYS)
    return naive_open.replace(tzinfo=VENUE_TIMEZONE)


def is_error_response(response):
    """Upace returns error=0 on success. Anything else means something went wrong."""
    return response.get("error") not in (None, 0, "0")


# --- Log line formatting -------------------------------------------------
#
# Every booking attempt writes one aligned, pipe-separated line so the file
# can be skimmed (or grepped) without reading prose:
#
#   2026-05-05 10:15:05.035 | WAITLIST | Natwar (ND) Patel | Pilates ...
#     ... | Sat 2026-05-09 9:15 AM | opens 10:15:00 lag +5.035s | <Upace message>

# Column widths. Anything longer is truncated with an ellipsis so the
# columns stay aligned.
_ACCOUNT_WIDTH = 18
_CLASS_WIDTH = 26
_OUTCOME_WIDTH = 8

_WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]


def classify_outcome(success, message):
    """Turn a Upace response into BOOKED / WAITLIST / FAILED.

    Upace returns error=0 both for a real reservation AND for "you have been
    put on the waitlist", so success alone doesn't tell you whether someone
    actually got a seat. The message text is the only way to tell them apart,
    and the difference is the whole point of this log.
    """
    if not success:
        return "FAILED"
    if "waitlist" in (message or "").lower():
        return "WAITLIST"
    return "BOOKED"


def _fit(text, width):
    """Pad or truncate so a column keeps its width."""
    text = (text or "").strip()
    if len(text) > width:
        return text[: width - 1] + "\u2026"
    return text.ljust(width)


def _format_lag(seconds):
    """Human-readable 'how late were we' for the timing column."""
    if seconds is None:
        return "lag n/a"
    if abs(seconds) < 120:
        return f"lag {seconds:+.3f}s"
    if abs(seconds) < 7200:
        return f"lag {seconds / 60:+.1f}m"
    return f"lag {seconds / 3600:+.1f}h"


def _format_timing(day, time, now):
    """Describe the T-5 reservation window and how far past it we responded."""
    open_at = compute_reservation_open_at(day, time)
    if open_at is None:
        return "opens ?        lag n/a"
    lag = (now - open_at).total_seconds()
    return f"opens {open_at.strftime('%H:%M:%S')} {_format_lag(lag)}"


def _format_class_datetime(day, time):
    """'Sat 2026-05-09 9:15 AM' — the weekday makes the list far easier to read."""
    parsed = parse_class_datetime(day, time)
    weekday = f"{_WEEKDAYS[parsed.weekday()]} " if parsed else ""
    return f"{weekday}{day or '?'} {time or '?'}".strip()


def format_booking_log_line(outcome, account_name, cls, message, now):
    """Build the single aligned line written to the bookings log file."""
    # Several class names contain a '|' ("Hydro HIIT | Shallow End"), which
    # would collide with the column separator. Swap it for a slash.
    class_name = (cls.class_name or "").replace("|", "/")

    return " | ".join([
        _fit(outcome, _OUTCOME_WIDTH),
        _fit(account_name, _ACCOUNT_WIDTH),
        _fit(class_name, _CLASS_WIDTH),
        _format_class_datetime(cls.day, cls.time),
        _format_timing(cls.day, cls.time, now),
        (message or "no message from Upace").strip(),
    ])


def profile_full_name(profile):
    """'First Last' from an /auth/retrieve response, or '' if missing."""
    data = profile.get("data")
    if not isinstance(data, dict):
        return ""
    first = (data.get("first_name") or "").strip()
    last = (data.get("last_name") or "").strip()
    return f"{first} {last}".strip()


def login_to_upace(db, account):
    """Log into Upace with this account's saved password.

    On success, saves the login token in account.api_key so future calls
    don't need to log in again. Returns True/False.

    (account.user_login_key and account.barcode belonged to the old API and
    are no longer used.)
    """
    if not account.upace_password:
        return False

    upace = UpaceClient()
    try:
        login = upace.login(account.email, account.upace_password)
        if is_error_response(login):
            logger.warning(
                "Upace login failed for %s: %s", account.email, login.get("message"),
            )
            return False

        account.api_key = upace.api_key

        # Only fill in the display name if we don't have one yet, so names
        # the family already sees in the UI don't change under them.
        if not account.name:
            profile = upace.get_profile()
            if not is_error_response(profile):
                account.name = profile_full_name(profile) or account.email

        db.commit()
        return True
    finally:
        upace.close()


def make_upace_client_for_account(account):
    """Create an UpaceClient already set up with this account's token."""
    client = UpaceClient()
    client.api_key = account.api_key
    return client


def fetch_classes_for_date(db, account_id, date):
    """Get the list of available classes from Upace for a given date."""
    account = db.query(Account).filter(Account.id == account_id).first()
    if not account:
        return []

    # If we don't have fresh keys, log in first.
    if not account.api_key and not login_to_upace(db, account):
        return []

    upace = make_upace_client_for_account(account)
    try:
        response = upace.get_classes(date)

        # If the api_key expired, log in again and retry once.
        if is_error_response(response):
            if not login_to_upace(db, account):
                return []
            upace.api_key = account.api_key
            response = upace.get_classes(date)
            if is_error_response(response):
                return []

        class_list = response.get("class_index", [])
        result = []
        for cls in class_list:
            first = (cls.get("instructor_first_name") or "").strip()
            last = (cls.get("instructor_last_name") or "").strip()
            instructor = f"{first} {last}".strip() or "TBD"

            result.append({
                "id": cls.get("id"),
                "name": (cls.get("name") or "").strip(),
                "slot_id": cls.get("slot_id"),
                "day": date,
                "time": cls.get("start_time"),
                "instructor": instructor,
                "spots_available": int(cls.get("spots_available", 0)),
            })
        return result
    finally:
        upace.close()


def fetch_booked_classes(db, account_id):
    """Get the user's upcoming reservations from Upace."""
    account = db.query(Account).filter(Account.id == account_id).first()
    if not account:
        return []

    if not account.api_key and not login_to_upace(db, account):
        return []

    upace = make_upace_client_for_account(account)
    try:
        response = upace.get_my_reservations()

        if is_error_response(response):
            if not login_to_upace(db, account):
                return []
            upace.api_key = account.api_key
            response = upace.get_my_reservations()
            if is_error_response(response):
                return []

        result = []
        for item in response.get("reservations") or []:
            # Skip reservations that were cancelled or deleted.
            if item.get("cancelled_on") or item.get("deleted") in (1, "1", True):
                continue
            # Only classes; the same endpoint can also return equipment
            # or personal-training bookings.
            if item.get("type") not in (None, "class"):
                continue

            day, time = _split_datetime(item.get("start_time"))
            _, end_time = _split_datetime(item.get("end_time"))

            result.append({
                "id": item.get("id"),
                "class_id": item.get("class_id"),
                "slot_id": "",
                "name": (item.get("class_name") or "").strip(),
                "day": day,
                "time": time,
                "end_time": end_time,
                "instructor": _instructor_name(item),
                "room_name": item.get("room_name"),
                "wait_position": "",
                "waitlist_id": "",
            })

        # Waitlist spots come from a separate endpoint now. A failure here
        # only hides waitlist rows, so it doesn't fail the whole list.
        waitlists = upace.get_my_waitlists()
        if is_error_response(waitlists):
            logger.warning("Could not load waitlists: %s", waitlists.get("message"))
            waitlists = {"waitlists": []}

        for item in waitlists.get("waitlists") or []:
            day, time = _split_datetime(item.get("start_time"))
            _, end_time = _split_datetime(item.get("end_time"))
            if not day:
                day = item.get("date") or ""

            position = (
                item.get("position")
                or item.get("wait_position")
                or item.get("waitlist_position")
                or ""
            )
            name = item.get("class_name") or item.get("name") or ""

            result.append({
                # id stays empty so the UI renders this as a waitlist row.
                "id": "",
                "class_id": item.get("class_id"),
                "slot_id": "",
                "name": name.strip(),
                "day": day,
                "time": time,
                "end_time": end_time,
                "instructor": _instructor_name(item),
                "room_name": item.get("room_name"),
                "wait_position": str(position),
                "waitlist_id": str(item.get("id") or ""),
            })
        return result
    finally:
        upace.close()


def _split_datetime(value):
    """'2026-12-13 11:15:00' -> ('2026-12-13', '11:15:00'). Missing -> ('', '')."""
    text = (value or "").strip()
    if " " not in text:
        return "", text
    day, time = text.split(" ", 1)
    return day, time


def _instructor_name(item):
    """'First Last' for the class instructor, or 'TBD'."""
    first = (item.get("instructor_first_name") or "").strip()
    last = (item.get("instructor_last_name") or "").strip()
    return f"{first} {last}".strip() or "TBD"


# --- Staying logged in ----------------------------------------------------


def ensure_logged_in(db, account, force=False):
    """Make sure this account has a usable api_key, logging in only if needed.

    The old code logged in unconditionally at the top of every booking run —
    two sequential HTTPS round trips (CheckTheUser, then LoginTheUser) sitting
    directly in front of the first reservation, at the exact moment the race
    is being decided. Now the keys are established ahead of time by
    prewarm_accounts() and this is a no-op in the hot path.
    """
    if account.api_key and not force:
        return True
    return login_to_upace(db, account)


def prewarm_accounts(db, force=False):
    """Log every account in and open a TLS connection, ahead of a window.

    Called ~60 seconds before each reservation window (and periodically to
    keep keys from going stale), so that when the window actually opens the
    only thing left to do is send ReserveClass.

    Returns the number of accounts holding a usable key.
    """
    warm_connection_pool()

    ready = 0
    for account in db.query(Account).all():
        try:
            if ensure_logged_in(db, account, force=force):
                ready += 1
            else:
                logger.warning("Pre-warm: could not log in %s", account.name)
        except Exception as exc:
            logger.warning("Pre-warm failed for %s: %s", account.name, exc)
    return ready


# --- Claiming work --------------------------------------------------------


def claim_selections(db, selection_ids):
    """Atomically move rows from 'scheduled' to 'booking'; return those won.

    The UPDATE is conditional on the row still being 'scheduled', so if two
    workers race for the same selection exactly one of them gets a non-zero
    rowcount and proceeds. The loser books nothing.
    """
    claimed = []
    for selection_id in selection_ids:
        changed = db.query(SelectedClass).filter(
            SelectedClass.id == selection_id,
            SelectedClass.status == "scheduled",
        ).update({"status": CLAIMED_STATUS}, synchronize_session=False)
        if changed:
            claimed.append(selection_id)
    db.commit()
    return claimed


def release_claims(db, selection_ids):
    """Put claimed rows back to 'scheduled' so they get retried."""
    if not selection_ids:
        return 0
    released = db.query(SelectedClass).filter(
        SelectedClass.id.in_(selection_ids),
        SelectedClass.status == CLAIMED_STATUS,
    ).update({"status": "scheduled"}, synchronize_session=False)
    db.commit()
    return released


def release_stale_claims(db):
    """Reset any row left mid-flight by a crash or restart. Runs at startup."""
    released = db.query(SelectedClass).filter(
        SelectedClass.status == CLAIMED_STATUS,
    ).update({"status": "scheduled"}, synchronize_session=False)
    db.commit()
    if released:
        logger.info("Released %d selection(s) left mid-booking", released)
    return released


# --- Firing reservations in parallel --------------------------------------


@dataclass(frozen=True)
class _Attempt:
    """A self-contained snapshot of one reservation to make.

    Deliberately plain data: ORM objects are bound to the session that loaded
    them and are not safe to touch from another thread, so everything the
    worker needs is copied out first. The class_name/day/time fields also let
    this be handed straight to format_booking_log_line().
    """

    selection_id: str
    account_id: str
    account_name: str
    api_key: str
    class_id: str
    class_name: str
    day: str
    time: str
    slot_id: str


def _snapshot(account, cls):
    return _Attempt(
        selection_id=cls.id,
        account_id=account.id,
        account_name=account.name or account.email or account.id,
        api_key=account.api_key or "",
        class_id=cls.class_id,
        class_name=cls.class_name,
        day=cls.day,
        time=cls.time,
        slot_id=cls.slot_id,
    )


def _reserve_worker(attempt):
    """Issue one reservation call. Pure HTTP, touches no database."""
    upace = UpaceClient()
    upace.api_key = attempt.api_key
    try:
        response = upace.reserve_class(
            class_id=attempt.class_id,
            date=attempt.day,
        )
    finally:
        upace.close()
    return attempt, response, datetime.now(tz=VENUE_TIMEZONE)


def _run_parallel(attempts):
    """Fire every reservation at once and collect the responses.

    All calls are submitted before any of them is waited on, so the requests
    leave within milliseconds of each other instead of queueing behind one
    another. Ordering of the returned list is not meaningful.
    """
    if not attempts:
        return []

    results = []
    workers = min(len(attempts), BOOKING_MAX_WORKERS)
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="reserve") as pool:
        futures = {pool.submit(_reserve_worker, item): item for item in attempts}
        for future in as_completed(futures):
            attempt = futures[future]
            try:
                results.append(future.result())
            except Exception as exc:
                logger.error("Reservation call failed for %s: %s", attempt.class_name, exc)
                results.append((
                    attempt,
                    {"error": 1, "message": f"request failed: {exc}"},
                    datetime.now(tz=VENUE_TIMEZONE),
                ))
    return results


# Phrases that suggest the api_key went stale rather than the reservation
# being genuinely refused. Only these get a second attempt — retrying a real
# rejection like "You have already made this reservation!" just produces
# another rejection.
_AUTH_HINTS = (
    "not logged in",
    "api_key",
    "api key",
    "invalid key",
    "unauthorized",
    "unauthenticated",
    "token",
    "session",
    "login",
)


def _looks_like_auth_failure(response):
    if not is_error_response(response):
        return False
    message = (response.get("message") or "").strip().lower()
    if not message:
        return True
    return any(hint in message for hint in _AUTH_HINTS)


def _retry_auth_failures(db, raw_results):
    """Re-login and retry only the attempts that failed for auth reasons."""
    keep = []
    retries = []
    relogged = {}

    for attempt, response, finished in raw_results:
        if not _looks_like_auth_failure(response):
            keep.append((attempt, response, finished))
            continue

        account = db.query(Account).filter(Account.id == attempt.account_id).first()
        if account is None:
            keep.append((attempt, response, finished))
            continue

        if attempt.account_id not in relogged:
            relogged[attempt.account_id] = login_to_upace(db, account)

        if relogged[attempt.account_id]:
            retries.append(replace(
                attempt,
                api_key=account.api_key or "",
            ))
        else:
            keep.append((attempt, response, finished))

    if retries:
        logger.info("Retrying %d reservation(s) after re-login", len(retries))
        keep.extend(_run_parallel(retries))
    return keep


def _persist_results(db, raw_results):
    """Write outcomes to the log, booking_history, and the selection rows.

    Runs after every HTTP call has come back, so none of this database work
    sits in the critical path.
    """
    ordered = sorted(
        raw_results,
        key=lambda item: (item[0].day or "", item[0].time or "", item[0].class_name or ""),
    )

    results = []
    for attempt, response, finished in ordered:
        success = not is_error_response(response)
        message = response.get("message")

        # BOOKED / WAITLIST / FAILED. Upace reports a waitlist placement
        # as a success, so without this split the log would claim a seat
        # was booked when the person is actually standing in line.
        outcome = classify_outcome(success, message)

        # One line per attempt → bookings log file. This is the
        # only thing that file ever contains, so it's easy to scan.
        log_line = format_booking_log_line(
            outcome, attempt.account_name, attempt, message, finished,
        )
        if outcome == "BOOKED":
            booking_log.info(log_line)
        else:
            booking_log.warning(log_line)

        # Record the attempt in booking_history.
        db.add(BookingHistory(
            id=str(uuid.uuid4()),
            account_id=attempt.account_id,
            class_id=attempt.class_id,
            class_name=attempt.class_name,
            success=success,
            message=message,
        ))

        # Update the selection row's status. The DB column is a naive
        # DateTime, so we store venue-local wall-clock time (with the tz
        # stripped) to keep stored values consistent across host timezones.
        cls = db.query(SelectedClass).filter(
            SelectedClass.id == attempt.selection_id,
        ).first()
        if cls is not None:
            cls.status = "booked" if success else "failed"
            cls.attempted_at = finished.replace(tzinfo=None)
            cls.last_message = message

        results.append({
            "selection_id": attempt.selection_id,
            "class_id": attempt.class_id,
            "class_name": attempt.class_name,
            "day": attempt.day,
            "success": success,
            "message": message,
            "outcome": outcome,
        })

    db.commit()
    return results


def book_selected_classes(db, account_id, selection_ids=None):
    """Book the given selections on Upace. If selection_ids is empty, book all.

    Used by the manual "Reserve Now" button. Every class for this account is
    reserved concurrently rather than one after another.
    """
    account = db.query(Account).filter(Account.id == account_id).first()
    if not account:
        raise ValueError("Account not found")

    if not ensure_logged_in(db, account):
        raise RuntimeError("Could not log into Upace")

    # Figure out which selections to book.
    query = db.query(SelectedClass).filter(SelectedClass.account_id == account_id)
    if selection_ids:
        query = query.filter(SelectedClass.id.in_(selection_ids))
    selections = query.order_by(SelectedClass.day.asc(), SelectedClass.time.asc()).all()

    results = []
    attempts = []
    for cls in selections:
        # Skip anything we've already booked.
        if cls.status == "booked":
            results.append({
                "selection_id": cls.id,
                "class_id": cls.class_id,
                "class_name": cls.class_name,
                "day": cls.day,
                "success": True,
                "message": cls.last_message or "Already booked",
                "skipped": True,
            })
            continue
        attempts.append(_snapshot(account, cls))

    if attempts:
        raw = _retry_auth_failures(db, _run_parallel(attempts))
        results.extend(_persist_results(db, raw))

    return results


def book_due_selections(db):
    """Book everything that is due right now, across every account at once.

    This is the auto-booking path. Accounts used to be walked one at a time,
    each paying its own login before its first reservation, so whichever
    account came second in the table was several seconds behind the first and
    lost every contested seat. Now all accounts and all of their classes are
    snapshotted first and fired together.
    """
    attempts = []
    claimed_ids = []

    for account in db.query(Account).all():
        due = find_due_selections(db, account.id)
        if not due:
            continue

        claimed = set(claim_selections(db, [cls.id for cls in due]))
        if not claimed:
            continue

        if not ensure_logged_in(db, account):
            logger.error("Could not log into Upace for %s — deferring", account.name)
            release_claims(db, list(claimed))
            continue

        claimed_ids.extend(claimed)
        for cls in due:
            if cls.id in claimed:
                attempts.append(_snapshot(account, cls))

    if not attempts:
        return []

    logger.info(
        "Reserving %d class(es) across %d account(s), all in parallel",
        len(attempts),
        len({item.account_id for item in attempts}),
    )

    try:
        raw = _retry_auth_failures(db, _run_parallel(attempts))
        return _persist_results(db, raw)
    except Exception:
        # Never leave rows stranded in the claimed state.
        release_claims(db, claimed_ids)
        raise


def find_due_selections(db, account_id):
    """Return 'scheduled' selection rows whose T-5 day window has opened."""
    now = datetime.now(tz=VENUE_TIMEZONE)
    candidates = db.query(SelectedClass).filter(
        SelectedClass.account_id == account_id,
        SelectedClass.status == "scheduled",
    ).all()

    due = []
    for cls in candidates:
        open_at = compute_reservation_open_at(cls.day, cls.time)
        if open_at is not None and open_at <= now:
            due.append(cls)
    return due


def find_due_selection_ids(db, account_id):
    """Ids of 'scheduled' selections whose T-5 day window has opened."""
    return [cls.id for cls in find_due_selections(db, account_id)]


def find_upcoming_windows(db, within_minutes):
    """Distinct moments in the near future when a reservation window opens.

    The scheduler uses this to place a job at the exact instant each window
    opens instead of stumbling onto it on the next poll. Selections that
    share an opening moment (both grandparents wanting the same 8:30 class)
    collapse to one moment, and therefore to one parallel burst.
    """
    now = datetime.now(tz=VENUE_TIMEZONE)
    horizon = now + timedelta(minutes=within_minutes)

    moments = set()
    for cls in db.query(SelectedClass).filter(
        SelectedClass.status == "scheduled",
    ).all():
        open_at = compute_reservation_open_at(cls.day, cls.time)
        if open_at is not None and now < open_at <= horizon:
            moments.add(open_at.replace(microsecond=0))
    return sorted(moments)
