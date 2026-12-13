# This file talks to the gym's Upace website.
#
# Upace has a mobile API. We mimic the same calls the mobile app makes:
#   1. CheckTheUser     -> give an email, get back a "user_login_key"
#   2. LoginTheUser     -> give the key + password, get back an api_key
#   3. upaceClasses     -> list the classes on a day
#   4. upaceMyReservations -> list the user's upcoming bookings
#   5. ReserveClass     -> book a class
#
# Nothing in this file knows about our database. It just makes HTTP calls.

import logging
import os
import threading
from datetime import datetime
from zoneinfo import ZoneInfo

import httpx


logger = logging.getLogger(__name__)

BASE_URL = "https://www.upaceapp.com/Api"
UID = "110"

# Upace can be slow to respond around the T-5 reservation window
# (everyone hits the API at once). httpx's 5s default was too tight.
REQUEST_TIMEOUT = float(os.getenv("UPACE_TIMEOUT_SECONDS", "20"))

# Same venue timezone as booking.py — duplicated here to avoid a circular
# import (booking.py already imports from this file).
VENUE_TIMEZONE = ZoneInfo(os.getenv("VENUE_TIMEZONE", "America/New_York"))


# --- Shared connection pool ----------------------------------------------
#
# Every UpaceClient used to build its own httpx.Client and throw it away, so
# each reservation paid a fresh DNS lookup + TCP handshake + TLS handshake —
# a few hundred milliseconds, spent at the exact moment we are racing other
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

    The response itself is irrelevant — a 404 warms the connection just as
    well as a 200. Failures are ignored: this is an optimisation, and a cold
    pool only costs latency, never correctness.
    """
    try:
        get_shared_client().get(BASE_URL, timeout=5.0)
        return True
    except Exception as exc:
        logger.debug("Connection pre-warm failed (harmless): %s", exc)
        return False


class UpaceClient:
    def __init__(self, shared=True):
        """Talk to Upace.

        By default this borrows the process-wide pooled client so warm,
        already-negotiated TLS connections get reused. Pass shared=False for
        an isolated client with its own pool (only useful in tests).
        """
        if shared:
            self.client = get_shared_client()
            self._owns_client = False
        else:
            self.client = httpx.Client(timeout=REQUEST_TIMEOUT)
            self._owns_client = True

        self.api_key = None
        self.user_login_key = None

    def close(self):
        """Release this client. A no-op when borrowing the shared pool —
        closing it would throw away the warm connections we want to keep."""
        if self._owns_client:
            self.client.close()

    def check_user(self, email):
        """Step 1 of login: submit an email, get back a login key."""
        response = self.client.post(
            f"{BASE_URL}/CheckTheUser",
            data={"email": email, "password": "", "uid": UID},
        )
        return response.json()

    def login_user(self, user_login_key, password):
        """Step 2 of login: submit the key + password, get an api_key."""
        response = self.client.post(
            f"{BASE_URL}/LoginTheUser",
            data={
                "user_login_key": user_login_key,
                "email": "",
                "password": password,
                "app": "true",
            },
        )
        result = response.json()

        # If login worked, remember the keys so other calls can use them.
        if result.get("error") == 0:
            self.api_key = result.get("api_key")
            self.user_login_key = user_login_key
        return result

    def get_classes(self, date):
        """Get the list of classes on a given date (e.g. '2026-05-01')."""
        if not self.api_key:
            return {"error": 1, "message": "Not logged in"}

        # The mobile app sends the current time with this request so the
        # server knows which classes have already started. We do the same.
        # Must be venue-local time (Upace's frame of reference), not host
        # local time — they can differ on a UTC container.
        current_time = datetime.now(tz=VENUE_TIMEZONE).strftime("%H:%M:%S")

        response = self.client.post(
            f"{BASE_URL}/upaceClasses",
            data={
                "uid": UID,
                "api_key": self.api_key,
                "class_type": "class",
                "date": date,
                "time": current_time,
                "gym_id": "0",
            },
        )
        return response.json()

    def get_my_reservations(self):
        """Get the user's upcoming reservations from Upace."""
        if not self.api_key:
            return {"error": 1, "message": "Not logged in"}

        response = self.client.post(
            f"{BASE_URL}/upaceMyReservations",
            data={"uid": UID, "api_key": self.api_key},
        )
        return response.json()

    def reserve_class(self, user_id, class_id, slot_id, date):
        """Book a class."""
        if not self.api_key:
            return {"error": 1, "message": "Not logged in"}

        response = self.client.post(
            f"{BASE_URL}/ReserveClass",
            data={
                "user_id": user_id,
                "uid": UID,
                "api_key": self.api_key,
                "class_id": class_id,
                "slot_id": slot_id,
                "date": date,
                "class_type": "live",
            },
        )
        return response.json()
