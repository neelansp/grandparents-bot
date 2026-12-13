# This is the entry point for the backend. It:
#   1. Loads environment variables from backend/.env
#   2. Creates the database tables (if they don't exist yet)
#   3. Seeds the accounts table from the emails in .env
#   4. Starts the auto-booking background scheduler
#   5. Mounts the HTTP routes
#
# Run locally with:  python main.py

import logging
import os
from datetime import datetime
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware


BACKEND_DIR = Path(__file__).resolve().parent
load_dotenv(BACKEND_DIR / ".env", override=False)

# The console gets everything (helpful while developing). The log FILE
# only gets booking outcomes — one line per attempt to book a class —
# so it's easy to scan for "did this class get booked? when?" without
# wading through HTTP calls and scheduler ticks.
LOG_FILE = BACKEND_DIR / "data" / "api_calls.log"
LOG_FILE.parent.mkdir(parents=True, exist_ok=True)

# The log rolls over on the same cadence as the database housekeeping in
# maintenance.py, so the file never grows without bound. Keeping one old
# file means you can still look back at the previous window if you need to.
LOG_RETENTION_DAYS = int(os.getenv("RETENTION_DAYS", "14"))

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)

# Written to the top of a fresh log file so the columns are self-explanatory
# when someone opens it months from now.
LOG_LEGEND = (
    "# Grandparents Bot — booking outcomes. One line per attempt.\n"
    "# Columns: when (venue local time) | outcome | account | class |\n"
    "#          class date/time | timing | what Upace said\n"
    "#   outcome  BOOKED   = a real seat\n"
    "#            WAITLIST = the class was full; Upace put them in line\n"
    "#            FAILED   = the attempt was rejected\n"
    "#   timing   opens HH:MM:SS = the moment the T-5 reservation window opened\n"
    "#            lag +N.NNNs    = how long AFTER that window we got a response.\n"
    "#                             Small lag is good; a big lag means someone\n"
    "#                             else very likely took the seat first.\n"
    "#            lag n/a        = manual 'Reserve Now', no scheduled window\n"
    "\n"
)


def _write_legend_if_new(path):
    """Put the column legend at the top of an empty/missing log file."""
    try:
        if not path.exists() or path.stat().st_size == 0:
            path.write_text(LOG_LEGEND, encoding="utf-8")
    except OSError:
        pass


# The class times inside each log line are venue-local ("opens 10:15:00"),
# so the line's own timestamp has to be venue-local too — otherwise the two
# halves of the same line disagree by however far the host clock is from the
# gym's timezone (4-5 hours on a UTC Docker host, which made the old log
# genuinely misleading). The zone abbreviation is printed so there is no
# ambiguity when reading the file later.
#
# Defined here rather than imported from booking.py: this runs before the
# app modules are imported, and booking.py already imports from upace.py.
VENUE_TIMEZONE = ZoneInfo(os.getenv("VENUE_TIMEZONE", "America/New_York"))


class VenueTimeFormatter(logging.Formatter):
    """Formatter that renders asctime in the venue's timezone."""

    def formatTime(self, record, datefmt=None):
        moment = datetime.fromtimestamp(record.created, tz=VENUE_TIMEZONE)
        return moment.strftime(datefmt or "%Y-%m-%d %H:%M:%S")


# The console (what `docker compose logs` shows) also defaults to the host
# clock, which is UTC inside Docker. Switch it to venue time too, with
# milliseconds, so it lines up with the bookings file.
for _console_handler in logging.getLogger().handlers:
    _console_handler.setFormatter(VenueTimeFormatter(
        "%(asctime)s.%(msecs)03d %(levelname)s %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    ))


# Dedicated logger named "bookings". Anywhere in the code that wants to
# record a booking outcome calls logging.getLogger("bookings").info(...).
# Only this logger writes to the file. Millisecond timestamps so we can
# verify the scheduler fired at exactly T - 5 days.
#
# Guard against double-attaching: when uvicorn runs with reload=True it
# imports main.py twice in the same process (once as __mp_main__, once
# as main). Without this check, the same FileHandler gets attached
# twice and every booking ends up logged twice.
booking_log = logging.getLogger("bookings")
booking_log.setLevel(logging.INFO)
if not booking_log.handlers:
    _write_legend_if_new(LOG_FILE)
    _booking_handler = TimedRotatingFileHandler(
        LOG_FILE,
        when="D",
        interval=LOG_RETENTION_DAYS,
        backupCount=1,
        encoding="utf-8",
    )
    _booking_handler.setFormatter(VenueTimeFormatter(
        "%(asctime)s.%(msecs)03d %(zone)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    ))

    # Stamp every "bookings" record with the venue timezone abbreviation.
    class _ZoneFilter(logging.Filter):
        def filter(self, record):
            record.zone = datetime.fromtimestamp(
                record.created, tz=VENUE_TIMEZONE,
            ).strftime("%Z")
            return True

    _booking_handler.addFilter(_ZoneFilter())
    booking_log.addHandler(_booking_handler)

    # After a rollover the new file is empty, so re-stamp the legend.
    _rotator_parent = _booking_handler.doRollover

    def _rollover_with_legend():
        _rotator_parent()
        _write_legend_if_new(LOG_FILE)

    _booking_handler.doRollover = _rollover_with_legend

logger = logging.getLogger(__name__)
logger.info("Booking outcomes logged to: %s", LOG_FILE)


# Import AFTER load_dotenv so env-var-driven modules see the values.
from database import create_tables
from routes.accounts import router as accounts_router
from routes.classes import router as classes_router
from routes.presets import router as presets_router
from scheduler import start_scheduler
from seed import seed_accounts


app = FastAPI(title="Grandparents Workout Class Bot")


# The frontend runs on a different port, so the browser blocks API calls
# by default. CORS tells the browser "it's OK, let these origins through."
ALLOWED_ORIGINS = [
    "http://localhost:3000",
    "http://localhost:5173",
]

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


app.include_router(accounts_router)
app.include_router(classes_router)
app.include_router(presets_router)


@app.on_event("startup")
def on_startup():
    logger.info("Starting up...")
    create_tables()

    try:
        seed_accounts()
    except Exception as exc:
        logger.error("Seeding accounts failed: %s", exc)

    start_scheduler()


@app.get("/health")
def health_check():
    return {"status": "ok"}


@app.get("/")
def root():
    return {"message": "Grandparents Workout Class Bot API"}


if __name__ == "__main__":
    import uvicorn

    # Reload mode watches the source files and restarts the app when one
    # changes. Handy while developing, but in Docker it only adds a second
    # watcher process, so it is off unless UVICORN_RELOAD=true is set.
    reload_setting = os.getenv("UVICORN_RELOAD", "false").strip().lower()
    reload_enabled = reload_setting in ("1", "true", "yes")

    uvicorn.run(
        "main:app",
        host=os.getenv("UVICORN_HOST", "0.0.0.0"),
        port=int(os.getenv("UVICORN_PORT", "8000")),
        reload=reload_enabled,
    )
