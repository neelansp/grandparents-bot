# This file talks to the gym's Upace API.
#
# In December 2026 Upace retired the old form-post API at
# https://www.upaceapp.com/Api (CheckTheUser, LoginTheUser, ReserveClass...).
# Calls to it now fail with "Please update to the latest version in the
# Apple Store or Google Play". The current mobile app (Parks And Rec 6.0.2)
# uses a JSON REST API at https://upace.app/api instead. We mimic the same
# calls the app makes:
#
#   1. POST /auth/login/legacy           -> email + password, get a token
#   2. GET  /auth/retrieve               -> the logged-in user's profile
#   3. GET  /classes/reservations/list   -> list the classes on a day
#   4. GET  /reservations/mine           -> the user's upcoming reservations
#   5. GET  /waitlists/mine              -> the user's upcoming waitlist spots
#   6. POST /reserve                     -> book a class
#
# Every request carries the app's identity headers (x-app-version etc.).
# If Upace starts asking for an update again, bump UPACE_APP_VERSION and
# UPACE_APP_BUILD to match the newest app; no code change needed.
#
# The token from step 1 is a JWT that lasts 48 hours. It is stored in the
# existing Account.api_key column, and the scheduler's keepalive logs in
# again every 30 minutes, so it never gets close to expiring.
#
# Every method returns a dict with an "error" key (0 = success, 1 = failure)
# and a "message" key, the same contract the old API had, so booking.py can
# keep using is_error_response() unchanged.
#
# Nothing in this file knows about our database. It just makes HTTP calls.

import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime
from zoneinfo import ZoneInfo

import httpx


logger = logging.getLogger(__name__)

BASE_URL = os.getenv("UPACE_BASE_URL", "https://upace.app/api")

# Our gym's id on Upace ("Morrisville Aquatics & Fitness Center"). The old
# API called this "uid"; the new one calls it "university_id".
UNIVERSITY_ID = os.getenv("UPACE_UNIVERSITY_ID", os.getenv("UID", "110"))

# Identity of the mobile app we are mimicking. These are the values the
# Parks And Rec app sent when it was captured on 2026-12-13.
APP_VERSION = os.getenv("UPACE_APP_VERSION", "6.0.2")
APP_BUILD = os.getenv("UPACE_APP_BUILD", "12")
APP_PLATFORM = os.getenv("UPACE_APP_PLATFORM", "ios")
APP_BUNDLE_ID = os.getenv("UPACE_APP_BUNDLE_ID", "com.upace.parksandrec")
USER_AGENT = os.getenv(
    "UPACE_USER_AGENT",
    f"ParksAndRec/{APP_BUILD} CFNetwork/3860.300.31 Darwin/25.2.0",
)

# How far ahead to look when listing the user's reservations and waitlist
# spots. These match the ranges the app itself asks for.
RESERVATIONS_LOOKAHEAD_DAYS = 183
WAITLISTS_LOOKAHEAD_DAYS = 90

# Upace can be slow to respond around the T-5 reservation window
# (everyone hits the API at once). httpx's 5s default was too tight.
REQUEST_TIMEOUT = float(os.getenv("UPACE_TIMEOUT_SECONDS", "20"))

# Same venue timezone as booking.py, duplicated here to avoid a circular
# import (booking.py already imports from this file).
VENUE_TIMEZONE = ZoneInfo(os.getenv("VENUE_TIMEZONE", "America/New_York"))

# Text Upace returns when it decides our app version is too old.
_UPDATE_REQUIRED_HINT = "update to the latest version"


# --- Shared connection pool ----------------------------------------------
#
# Every UpaceClient used to build its own httpx.Client and throw it away, so
# each reservation paid a fresh DNS lookup + TCP handshake + TLS handshake,
# a few hundred milliseconds spent at the exact moment we are racing other
# people for a seat.
#
# One process-wide pooled client fixes that. Connections opened during the
# pre-warm (60s before the window) are still alive and idle in the pool when
# the reservation calls fire, so those calls start sending immediately.
#
# httpx.Client is thread-safe, which is what lets every account and every
# class issue its reservation concurrently over this one pool.
_POOL_LIMITS = httpx.Limits(
    max_connections=32,
    max_keepalive_connections=32,
    keepalive_expiry=300.0,
)

_shared_client = None
_shared_client_lock = threading.Lock()


def get_shared_client():
    """Return the process-wide pooled httpx client, creating it if needed."""
    global _shared_client
    with _shared_client_lock:
        if _shared_client is None or _shared_client.is_closed:
            _shared_client = httpx.Client(
                timeout=REQUEST_TIMEOUT,
                limits=_POOL_LIMITS,
            )
        return _shared_client


def _open_one_connection():
    """Make one throwaway request so a TLS connection is left open in the pool."""
    try:
        get_shared_client().get(BASE_URL, timeout=5.0)
        return True
    except Exception as exc:
        logger.debug("Connection pre-warm failed (harmless): %s", exc)
        return False


def warm_connection_pool(count=1):
    """Open `count` TLS connections to Upace ahead of time, ready and idle.

    One reservation uses one connection, so when several classes fire at
    once, each needs its own warm connection. Opening them one after another
    would just reuse the same connection, so the requests are sent at the
    same time from separate threads, which forces the pool to open `count`
    separate connections.

    The response itself is irrelevant: a 404 warms the connection just as
    well as a 200. Failures are ignored, because this is an optimisation and
    a cold connection only costs latency, never correctness.

    Returns how many connections were opened successfully.
    """
    if count < 1:
        count = 1
    if count > _POOL_LIMITS.max_connections:
        count = _POOL_LIMITS.max_connections

    if count == 1:
        if _open_one_connection():
            return 1
        return 0

    with ThreadPoolExecutor(max_workers=count, thread_name_prefix="warm") as pool:
        outcomes = list(pool.map(lambda _index: _open_one_connection(), range(count)))

    opened = 0
    for outcome in outcomes:
        if outcome:
            opened += 1
    return opened


# ===== Clock check =====
#
# Upace decides whether a window is open using ITS clock. We decide when to
# fire using the NAS clock. If the NAS is half a second slow, every booking
# is half a second late, no matter how fast the code is.
#
# Every Upace response carries a Date header with the server's time, but
# only to the whole second. One sample is therefore +/- 1 second, which is
# useless. Many samples spread across a second narrow it down: each sample
# says "the server's clock read D (somewhere in [D, D+1)) at some moment
# between when we sent the request and when the answer came back". Every
# sample gives a range for the offset, and the true offset must be inside
# all of the ranges at once, so we keep the overlap.
#
# The spacing is deliberately not a round fraction of a second, so the
# samples land at different points within the second and catch the moment
# the server's second ticks over. That tick is what pins the offset down.

CLOCK_SAMPLES = int(os.getenv("CLOCK_SAMPLES", "17"))
CLOCK_SAMPLE_SPACING_SECONDS = float(os.getenv("CLOCK_SAMPLE_SPACING_SECONDS", "0.061"))


def measure_clock_skew(samples=None, spacing=None):
    """Estimate how far Upace's clock is ahead of ours, in seconds.

    Returns (skew, uncertainty) where skew = Upace time minus local time
    (positive means the NAS clock is behind Upace) and uncertainty is the
    full width of the range it could be in. Returns None if no usable
    Date headers came back.
    """
    if samples is None:
        samples = CLOCK_SAMPLES
    if spacing is None:
        spacing = CLOCK_SAMPLE_SPACING_SECONDS

    client = get_shared_client()
    lowest_possible = None
    highest_possible = None

    for index in range(samples):
        if index > 0:
            time.sleep(spacing)

        sent_at = time.time()
        try:
            response = client.get(BASE_URL, timeout=5.0)
        except Exception as exc:
            logger.debug("Clock sample failed: %s", exc)
            continue
        received_at = time.time()

        date_header = response.headers.get("date")
        if not date_header:
            continue
        try:
            server_second = parsedate_to_datetime(date_header).timestamp()
        except (TypeError, ValueError):
            continue

        # The server's real time S is in [server_second, server_second + 1),
        # and it happened locally at some L in [sent_at, received_at].
        # The offset S - L is therefore inside this range:
        sample_low = server_second - received_at
        sample_high = server_second + 1.0 - sent_at

        if lowest_possible is None or sample_low > lowest_possible:
            lowest_possible = sample_low
        if highest_possible is None or sample_high < highest_possible:
            highest_possible = sample_high

    if lowest_possible is None or highest_possible is None:
        return None

    # Ranges that do not overlap mean the samples disagree (for example the
    # server clock jumped). Fall back to the middle of the two edges and
    # report a large uncertainty so the caller does not trust it.
    if lowest_possible > highest_possible:
        middle = (lowest_possible + highest_possible) / 2.0
        return middle, abs(lowest_possible - highest_possible) + 1.0

    skew = (lowest_possible + highest_possible) / 2.0
    uncertainty = highest_possible - lowest_possible
    return skew, uncertainty


def _to_int_if_numeric(value):
    """Upace's JSON API wants numeric ids as numbers; our DB stores strings."""
    if isinstance(value, int):
        return value
    text = str(value).strip()
    if text.isdigit():
        return int(text)
    return text


class UpaceClient:
    def __init__(self, shared=True, transport=None):
        """Talk to Upace.

        By default this borrows the process-wide pooled client so warm,
        already-negotiated TLS connections get reused. Pass shared=False for
        an isolated client with its own pool (only useful in tests). A custom
        httpx transport can also be passed for tests.
        """
        if shared and transport is None:
            self.client = get_shared_client()
            self._owns_client = False
        else:
            self.client = httpx.Client(timeout=REQUEST_TIMEOUT, transport=transport)
            self._owns_client = True

        # The login token. Named api_key because that is the DB column and
        # the attribute booking.py already passes around.
        self.api_key = None
        self.refresh_token = None

    def close(self):
        """Release this client. A no-op when borrowing the shared pool,
        because closing it would throw away the warm connections we want."""
        if self._owns_client:
            self.client.close()

    # --- Plumbing ---------------------------------------------------------

    def _headers(self):
        """The headers the mobile app sends with every request."""
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Accept-Language": "en-US,en;q=0.9",
            "User-Agent": USER_AGENT,
            "x-requested-with": APP_BUNDLE_ID,
            "x-source": "MOBILE",
            "x-platform": APP_PLATFORM,
            "x-app-version": APP_VERSION,
            "x-app-build": APP_BUILD,
        }
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    def _request(self, method, path, params=None, json_body=None):
        """Send one request and normalise the answer to {"error", "message", ...}.

        Network errors (timeouts, DNS failures) are not caught here; callers
        already handle those.
        """
        response = self.client.request(
            method,
            f"{BASE_URL}{path}",
            params=params,
            json=json_body,
            headers=self._headers(),
        )

        # Parse the body. Anything that isn't JSON becomes an empty dict.
        try:
            body = response.json()
        except ValueError:
            body = {}

        # Some endpoints return a bare list; wrap it so we can add keys.
        if isinstance(body, dict):
            result = dict(body)
        else:
            result = {"data": body}

        # Success means a 2xx status AND the body not saying success=false.
        # (Some endpoints, like /waitlists/mine, have no "success" key.)
        http_ok = response.status_code < 400
        body_ok = result.get("success") is not False
        succeeded = http_ok and body_ok

        message = result.get("message")
        if not succeeded and not message:
            message = f"HTTP {response.status_code} from Upace"

        # Make expired/invalid tokens recognisable to booking.py's
        # _looks_like_auth_failure(), which retries after a fresh login.
        if response.status_code == 401:
            message = f"Unauthorized: {message}"

        if message and _UPDATE_REQUIRED_HINT in message.lower():
            logger.error(
                "Upace rejected app version %s (build %s). Set UPACE_APP_VERSION "
                "and UPACE_APP_BUILD to the newest Parks And Rec app values.",
                APP_VERSION,
                APP_BUILD,
            )

        result["error"] = 0 if succeeded else 1
        result["message"] = message
        result["status_code"] = response.status_code
        return result

    def _require_login(self):
        """Return an error dict if we have no token, else None."""
        if not self.api_key:
            return {"error": 1, "message": "Not logged in"}
        return None

    # --- Calls ------------------------------------------------------------

    def login(self, email, password):
        """Log in with email + password. On success, keeps the token."""
        result = self._request(
            "POST",
            "/auth/login/legacy",
            json_body={
                "email": email,
                "password": password,
                # The app sends an empty string here; the server works out
                # the gym from the account.
                "university_id": "",
            },
        )

        token = result.get("token")
        if result["error"] == 0 and token:
            self.api_key = token
            self.refresh_token = result.get("refresh_token")
        elif result["error"] == 0:
            # A 200 with no token is still a failed login for our purposes.
            result["error"] = 1
            result["message"] = result.get("message") or "Upace returned no token"
        return result

    def get_profile(self):
        """Get the logged-in user's profile (name, gym, passes)."""
        not_logged_in = self._require_login()
        if not_logged_in:
            return not_logged_in
        return self._request("GET", "/auth/retrieve")

    def get_classes(self, date):
        """Get the list of classes on a given date (e.g. '2026-05-01').

        The class list is returned under "class_index", the key the old API
        used, so booking.py's parsing code stays the same.
        """
        not_logged_in = self._require_login()
        if not_logged_in:
            return not_logged_in

        result = self._request(
            "GET",
            "/classes/reservations/list",
            params={
                "university_id": UNIVERSITY_ID,
                "date": date,
                "exclude_if_closed_or_cancelled": "true",
                "exclude_past_classes": "true",
            },
        )
        classes = result.get("classes")
        if not isinstance(classes, list):
            classes = []
        result["class_index"] = classes
        return result

    def get_my_reservations(self):
        """Get the user's upcoming reservations.

        Returned as a list under "reservations".
        """
        not_logged_in = self._require_login()
        if not_logged_in:
            return not_logged_in

        today = datetime.now(tz=VENUE_TIMEZONE).date()
        end = today + timedelta(days=RESERVATIONS_LOOKAHEAD_DAYS)
        result = self._request(
            "GET",
            "/reservations/mine",
            params={
                "start_time": today.isoformat(),
                "end_time": end.isoformat(),
                "sort_order": "DESC",
                "include_family_reservations": "true",
            },
        )

        data = result.get("data")
        reservations = []
        if isinstance(data, dict) and isinstance(data.get("reservations"), list):
            reservations = data["reservations"]
        result["reservations"] = reservations
        return result

    def get_my_waitlists(self):
        """Get the user's upcoming class waitlist spots.

        Returned as a list under "waitlists".
        """
        not_logged_in = self._require_login()
        if not_logged_in:
            return not_logged_in

        today = datetime.now(tz=VENUE_TIMEZONE).date()
        end = today + timedelta(days=WAITLISTS_LOOKAHEAD_DAYS)
        result = self._request(
            "GET",
            "/waitlists/mine",
            params={
                "start_time": today.isoformat(),
                "end_time": end.isoformat(),
                "type": "class",
            },
        )

        data = result.get("data")
        waitlists = []
        if isinstance(data, list):
            waitlists = data
        elif isinstance(data, dict) and isinstance(data.get("waitlists"), list):
            waitlists = data["waitlists"]
        result["waitlists"] = waitlists
        return result

    def reserve_class(self, class_id, date):
        """Book a class on a date. The new API no longer needs slot_id."""
        not_logged_in = self._require_login()
        if not_logged_in:
            return not_logged_in

        return self._request(
            "POST",
            "/reserve",
            json_body={
                "class_id": _to_int_if_numeric(class_id),
                "date": date,
                "is_virtual": False,
                "type": "class",
            },
        )
