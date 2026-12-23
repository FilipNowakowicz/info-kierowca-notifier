#!/usr/bin/env python3
"""Single owner of the runtime state/config file locations.

These paths used to be re-spelled in five modules (notifier, app,
auth.session, booking.reschedule, web.server, browser.cdp).
That mattered more than it looks: the project's promise that a packaged
binary and a `python -m info_kierowca_notifier` run share the same config,
session and history
holds only as long as every one of those copies agrees, and a typo in any of
them would silently split state in two rather than fail loudly.

This module deliberately imports nothing from the rest of the project, so it
can sit at the bottom of the import graph and be safely imported everywhere.
"""
import os
from pathlib import Path

__version__ = "2.8.0"

# Set by the Docker image (see docs/DOCKER.md): no desktop browser to open;
# the reservation browser runs on the container's virtual screen instead.
SERVICE_MODE = os.environ.get("INFO_KIEROWCA_SERVICE") == "1"

CONFIG_DIR = Path.home() / ".config" / "info-kierowca-notifier"
CONFIG_FILE = CONFIG_DIR / "config.json"
SESSION_FILE = CONFIG_DIR / "session.json"

STATE_DIR = Path.home() / ".local" / "state" / "info-kierowca-notifier"
LOG_FILE = STATE_DIR / "notifier.log"
STATUS_FILE = STATE_DIR / "status.json"
# A plain flag file rather than a config.json field, so pausing is a quick
# runtime toggle independent of saved settings, and works the same whether
# checks are driven by the app module's in-process loop or a systemd timer tick.
PAUSE_FILE = STATE_DIR / "paused"
AUTO_REFRESH_LOCK = STATE_DIR / "auto-refresh.lock"
# Cooperative request consumed by the relogin helper itself. Keeping this
# separate from the lock means the dashboard never has to kill a PID obtained
# from a writable state file to restart a forgotten QR flow.
AUTO_REFRESH_RESTART_REQUEST = STATE_DIR / "auto-refresh.restart"
# Persisted exponential backoff for failed unattended QR relogins.  It is
# separate from the lock: a lock prevents concurrency; this prevents a failed
# flow from being launched again on every poll cycle or after an app restart.
RELOGIN_BACKOFF_FILE = STATE_DIR / "relogin-backoff.json"

# Both added 2026-07-20 for booking.reschedule's experimental
# auto_confirm_reschedule flow (see booking.launch.trigger_open_browser() and
# booking.reschedule.try_select_target_slot()). RESCHEDULE_LOG_FILE is
# separate from LOG_FILE rather than shared with it: that one's written via
# a RotatingFileHandler from notifier.py's own process, and a detached
# subprocess writing raw stdout into the same path could straddle a
# rotation and silently write into an already-renamed file. This one is a
# plain append-only file with no rotation — events here are rare (one
# reschedule attempt at a time, not once a tick) so it isn't expected to
# grow the way the poll log does.
RESCHEDULE_LOG_FILE = STATE_DIR / "reschedule.log"
RESCHEDULE_CONFIRM_COOLDOWN_FILE = STATE_DIR / "reschedule-confirm-cooldown"
RESCHEDULE_DIAGNOSTICS_DIR = STATE_DIR / "reschedule-diagnostics"

# The pre-warmed booking browser (booking.reservation --standby): its heartbeat
# and state, and the file booking.launch drops a winning hit into so the
# waiting browser books it instead of a cold Chrome start.
BOOKING_STANDBY_FILE = STATE_DIR / "booking-standby.json"
BOOKING_TRIGGER_FILE = STATE_DIR / "booking-trigger.json"

# Same rationale as RESCHEDULE_LOG_FILE (own file, not LOG_FILE, for the same
# rotation-race reason) — auth.session's stdout used to go to
# DEVNULL, leaving no record of what an auto-triggered relogin actually did.
AUTO_REFRESH_LOG_FILE = STATE_DIR / "auto-refresh.log"

# The latest Profil Zaufany SMS code forwarded by the phone (auth.sms_webhook),
# read by the relogin helper in place of Google Messages Web.
PZ_SMS_CODE_FILE = STATE_DIR / "pz-sms-code.json"
# When the phone last forwarded a Profil Zaufany SMS (a time only, no code):
# the dashboard and Settings show it so a broken forwarding shows up early.
PZ_SMS_LAST_FILE = STATE_DIR / "pz-sms-last.json"
# The mObywatel login code currently on screen in the relogin browser, so the
# dashboard's /mobywatel page can hand it to the phone's mObywatel app (auth.qr_push).
MOBYWATEL_CODE_FILE = STATE_DIR / "mobywatel-code.json"

# Static data shipped alongside the code (and bundled into the frozen build).
DATA_DIR = Path(__file__).parent / "data"
WORD_CENTERS_FILE = DATA_DIR / "word_centers.json"
CATEGORIES_FILE = DATA_DIR / "categories.json"


def ensure_config_dir():
    """Create CONFIG_DIR (config.json/session.json's home) private to this
    single-user tool, matching the 0600 those files themselves are already
    held to. mkdir's own ``mode`` only takes effect the moment the directory
    is created — ``exist_ok=True`` silently skips it otherwise — so the
    explicit chmod also backfills a directory created before this existed,
    when every caller's plain ``mkdir(parents=True, exist_ok=True)`` left it
    at the umask default (typically 0755).

    Windows gets neither the mode nor the chmod: see
    fileio.make_private_dir(), which _make_private_dir() below repeats because
    this module imports nothing from the project.
    """
    return _make_private_dir(CONFIG_DIR)


def ensure_state_dir():
    """Same as ensure_config_dir(), for STATE_DIR (status.json, logs, locks)."""
    return _make_private_dir(STATE_DIR)


def _make_private_dir(path):
    if os.name == "posix":
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
        path.chmod(0o700)
    else:
        path.mkdir(parents=True, exist_ok=True)
    return path


def empty_status():
    """The "nothing has happened yet" status shape, shared by
    notifier.load_status() (its fallback when status.json is missing/
    unreadable) and web.server.EMPTY_STATUS (the JSON served before the
    first check). Lives here — the one module both already import — so the two
    dashboards can't drift out of step, as they did once before (the dashboard
    copy had grown "urgent"/"paused" keys the notifier default lacked).

    A fresh dict (with fresh lists) each call on purpose: load_status()'s
    result is mutated in place by the poll loop, so a shared constant would let
    one caller's edits leak into the other's default.
    """
    return {
        "last_check": None,
        "outcome": None,
        "message": "",
        "urgent": False,
        "current_hits": [],
        "history": [],
        "paused": False,
        "next_check_at": None,
        "session_expires_estimate": None,
        "relogin_manual_required": False,
        "auth": None,
        "alarm_enabled": False,
    }
