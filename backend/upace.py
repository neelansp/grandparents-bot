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
from datetime import datetime, timedelta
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


def warm_connection_pool():
    """Open a TLS connection to Upace ahead of time so it is ready and idle.

    The response itself is irrelevant: a 404 warms the connection just as
    well as a 200. Failures are ignored, because this is an optimisation and
    a cold pool only costs latency, never correctness.
    """
    try:
        get_shared_client().get(BASE_URL, timeout=5.0)
        return True
    except Exception as exc:
        logger.debug("Connection pre-warm failed (harmless): %s", exc)
        return False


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
