#!/usr/bin/env python3
"""Unified entry point: a local web app (first-run setup wizard + dashboard)
plus the background poller, all in one process — meant to be run directly
(`python -m info_kierowca_notifier`) or packaged into a single no-console binary (see
pyinstaller.spec) so someone can just double-click it with zero setup.

Composes notifier (poll loop), web.server (status page), and auth.session
(Chrome/QR login) rather than reimplementing any of
them — see each module's own docstring for what it does on its own.
"""
import html
import http.server
import calendar
import json
import os
import re
import secrets
import signal
import socket
import socketserver
import sys
import threading
import time
import urllib.request
import webbrowser
from datetime import date, datetime, timedelta

from info_kierowca_notifier.auth import session as auto_refresh_session
from info_kierowca_notifier.auth import credentials as credential_store
from info_kierowca_notifier.auth import sms as sms_provider
from info_kierowca_notifier.auth import container_pz
from info_kierowca_notifier.auth import sms_webhook
from info_kierowca_notifier.web import guard
from info_kierowca_notifier.web import server as dashboard_server
from info_kierowca_notifier import alarm_transport
from info_kierowca_notifier import notifier
from info_kierowca_notifier import client
from info_kierowca_notifier import fileio
from info_kierowca_notifier.auth import launch as auth_launch
from info_kierowca_notifier.auth import qr_push
from info_kierowca_notifier.booking import launch as booking_launch
from info_kierowca_notifier.booking import reservation as open_logged_in_browser
from info_kierowca_notifier import tls_transport
from info_kierowca_notifier.paths import (
    CATEGORIES_FILE, CONFIG_DIR, MOBYWATEL_CODE_FILE, SERVICE_MODE, STATE_DIR, WORD_CENTERS_FILE,
)
from info_kierowca_notifier.web.templates import LOGIN_PAGE, TOOLBAR_HTML, WIZARD_PAGE

HOST = dashboard_server.HOST
PORT = dashboard_server.PORT
# Network binding is separate from the Host/Origin checks in web.guard. In the
# Docker image the listener must accept Docker's port forwarding, so it binds
# inside the container's own network namespace; compose.yaml publishes it on
# the host's loopback only, and every request still has to pass the guard.
BIND_HOST = "0.0.0.0" if SERVICE_MODE else HOST
# Fallback only, used before a config.json with its own poll_interval_seconds
# exists (see notifier.configured_poll_interval()); Settings sets the real one.
INTERVAL = notifier.DEFAULT_POLL_INTERVAL_SECONDS

# Static snapshot of every active DORD/WORD/MORD/PORD/ZORD center, fetched
# from the site's own (session-gated) dictionary endpoint — see
# fetch_word_centers.py, which regenerates this file. Baked in rather than
# fetched live because the wizard has to work before the user has ever
# logged in, and that endpoint needs a session. Location owned by paths.py.


def load_word_centers():
    try:
        with open(WORD_CENTERS_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return []


WORD_CENTERS = load_word_centers()

# Static snapshot of license categories (id/code/label), shown in the setup
# wizard's dropdown so a user picks "B — car" instead of the bare numeric id
# the API wants. Seeded with the confirmed B=5; refresh/extend with
# fetch_categories.py (session-gated, same reason as word_centers.json).
# Location owned by paths.py.


def load_categories():
    try:
        with open(CATEGORIES_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return [{"id": 5, "code": "B", "label": "B — car"}]


CATEGORIES = load_categories()

EXAM_TYPE_CHOICES = ("Theoretical", "Practice")

# The dashboard page with the interactive toolbar spliced in. Both halves are
# constant strings, so this is computed once at import rather than re-scanned
# and rebuilt on every "/" request.
DASHBOARD_PAGE = dashboard_server.PAGE.replace("</body>", TOOLBAR_HTML + "</body>")


# What the container can't do (docs/DOCKER.md): Profil Zaufany (no keyring)
# and Quit (the restart policy starts it again). Automatic booking does work
# there: its Chromium runs on the Xvfb screen the login viewer shows.
SERVICE_MODE_HTML = """<style>
  #ikw-quit-btn, .methods, #login-lead { display: none; }
</style>
<script>
  if (typeof setMethod === 'function') setMethod('mobywatel');
</script>
"""
PZ_OPTION = '<option value="profil_zaufany">Profil Zaufany</option>'
MOBYWATEL_OPTION = '<option value="mobywatel">mObywatel</option>'
# In container Profil Zaufany mode the account, password and SMS source all
# come from the server (.env, a Docker secret, the phone's Shortcuts
# automation), so Settings shows them as a read-only card instead of the
# desktop fields, and the login page logs in without asking for anything.
CONTAINER_PZ_HTML = """<style>
  #ikw-quit-btn, .methods, #pz-fields, #login_method, label[for="login_method"], #settings-pz-fields { display: none !important; }
</style>
<script>
  if (typeof setMethod === 'function') {
    setMethod('profil_zaufany');
    const lead = document.getElementById('login-lead');
    if (lead) lead.textContent = 'Logs in with the Profil Zaufany account set on the server. The SMS code comes from your phone.';
  }
</script>
"""
CONTAINER_PZ_CARD_SLOT = '<div id="container-pz-card"></div>'
CONTAINER_PZ_CARD = """<div class="auth-card" id="container-pz-card">
  <div class="auth-card-head">
    <span class="auth-dot" aria-hidden="true"></span>
    <span class="auth-card-title">Profil Zaufany</span>
    <span class="auth-badge">Automatic login</span>
  </div>
  <div class="auth-rows">
    <div class="auth-row"><span class="auth-key">Account</span><span class="auth-val">__ACCOUNT__</span></div>
    <div class="auth-row"><span class="auth-key">Password</span><span class="auth-val">Stored as a Docker secret</span></div>
    <div class="auth-row"><span class="auth-key">SMS code</span><span class="auth-val">Forwarded from your phone</span></div>
    <div class="auth-row"><span class="auth-key">Last SMS received</span><span class="auth-val" id="auth-last-sms">—</span></div>
    <div class="auth-row"><span class="auth-key">Logged in</span><span class="auth-val" id="auth-logged-in">—</span></div>
    <div class="auth-row"><span class="auth-key">Next automatic login</span><span class="auth-val" id="auth-next-login">—</span></div>
  </div>
  <div class="hint">Change these on the server: .env and secrets/pz_password, see docs/DOCKER.md.</div>
</div>"""


def mask_account(name):
    """Enough of the Profil Zaufany login to recognise it, not to read it."""
    name = (name or "").strip()
    if not name:
        return "—"
    local, at, domain = name.partition("@")
    shown = local[:2] if len(local) > 4 else local[:1]
    return f"{shown}•••{at}{domain}"


def container_pz_card():
    return CONTAINER_PZ_CARD.replace("__ACCOUNT__", html.escape(mask_account(container_pz.username())))


def for_service_mode(page):
    """Hide controls that do nothing in the container. No-op elsewhere."""
    if not SERVICE_MODE:
        return page
    if container_pz_mode():
        page = page.replace(MOBYWATEL_OPTION, "").replace(CONTAINER_PZ_CARD_SLOT, container_pz_card())
        return page.replace("</body>", CONTAINER_PZ_HTML + "</body>")
    return page.replace(PZ_OPTION, "").replace("</body>", SERVICE_MODE_HTML + "</body>")


def supported_login_methods():
    if not SERVICE_MODE:
        return ("mobywatel", "profil_zaufany")
    # The container has no keyring: Profil Zaufany only with a Docker secret
    # and the phone's SMS webhook (auth.container_pz).
    return ("profil_zaufany",) if container_pz.enabled() else ("mobywatel",)


def container_pz_mode():
    """The container logs in with Profil Zaufany, set up from its environment.

    login_method and pz_username then come from the environment rather than
    the wizard, which keeps showing its container (mObywatel) layout: the
    password lives in a Docker secret, not in the keyring the wizard's
    Profil Zaufany fields would save to.
    """
    return SERVICE_MODE and container_pz.enabled()


def apply_container_pz(config):
    config["login_method"] = "profil_zaufany"
    config["pz_username"] = container_pz.username()
    return config


def drop_unsupported_login_method(logger):
    """Switch a Profil Zaufany config copied into the container to mObywatel.

    The poller and the login helper read login_method from config.json, so
    without this every renewal would fail on the missing keyring and never
    show a QR code.
    """
    config = notifier.load_object(notifier.CONFIG_FILE)
    if config is None:
        return
    if container_pz_mode():
        if (config.get("login_method") != "profil_zaufany"
                or config.get("pz_username") != container_pz.username()):
            notifier.save_json(notifier.CONFIG_FILE, apply_container_pz(config))
            logger.info("outcome=login_method_changed detail=container_profil_zaufany")
        return
    if config.get("login_method", "mobywatel") not in supported_login_methods():
        config["login_method"] = "mobywatel"
        notifier.save_json(notifier.CONFIG_FILE, config)
        logger.info("outcome=login_method_changed detail=mobywatel_only_in_container")


def already_running():
    """True if something is already answering our status endpoint on PORT."""
    try:
        with socket.create_connection((HOST, PORT), timeout=0.3):
            pass
    except OSError:
        return False
    try:
        req = urllib.request.Request(f"http://{HOST}:{PORT}/status.json")
        with urllib.request.urlopen(req, timeout=1) as resp:
            return resp.status == 200
    except Exception:
        return False


def _login_kind(login_method):
    """'QR login' / 'Profil Zaufany login' -- the wording fragment for what a
    (re)login actually is, used across every relogin-trigger message below.
    Profil Zaufany authenticates with a saved username/password and an SMS
    code read from Google Messages, not a QR code, so text implying a QR
    must be scanned is simply wrong for it (see auth/session.py's own notes
    on this in CLAUDE.md) -- it was previously hardcoded to "QR login"
    everywhere regardless of the configured method.
    """
    return "Profil Zaufany login" if login_method == "profil_zaufany" else "QR login"


def check_session_valid():
    """Live probe for the manual 'Open browser' button: does session.json still
    refresh successfully? Same call notifier.run_check() makes at the top
    of every poll, just outside that loop so the button gets an answer
    immediately instead of waiting for the next tick.
    """
    session = notifier.load_object(notifier.SESSION_FILE)
    if session is None:
        return False
    status, _body, _headers = client.do_request(client.REFRESH_URL, session, method="GET")
    if status == 204:
        try:
            notifier.save_refreshed_session(session)
        except OSError:
            pass  # the session is valid either way; the next poll writes it back
        return True
    return False


def _wait_for_relogin_and_wake(prior_captured_at, wake_event):
    """Runs in a background thread after a forced relogin is launched, so
    the dashboard/scheduler notices the fresh session without waiting for the
    next regularly scheduled cycle (up to MAX_POLL_INTERVAL_SECONDS away).
    The poll loop treats this Event as a state/schedule wake-up. If a SEARCH
    was already due and is itself waiting for authentication, notifier.py
    keeps that due-search state separately and runs it immediately after the
    fresh captured_at appears; a wake from Settings still only reschedules.

    Watches for session.json's captured_at to actually change rather than
    just the auto-refresh lock clearing, since a stuck/failed relogin
    releases the lock too and waking on that alone would just re-run a
    check against the still-stale session.
    """
    time.sleep(2)  # grace period - mirrors login-status's own, covers the
    # moment right after launch before the process has acquired its lock
    deadline = time.time() + 3600
    while time.time() < deadline:
        if notifier.SESSION_FILE.exists():
            try:
                if notifier.load_json(notifier.SESSION_FILE).get("captured_at") != prior_captured_at:
                    break
            except Exception:
                pass
        if not auth_launch.auto_refresh_in_progress():
            break  # Chrome closed/crashed before scanning - nothing to wait on
        time.sleep(1)
    wake_event.set()


# ntfy's own topic rule (its server rejects anything else, so a topic outside
# this set means pushes silently never arrive). Keeping the saved value inside
# it also keeps it inert everywhere it's later interpolated - the settings
# page's JSON blob, and the https://ntfy.sh/<topic> URL push_ntfy() builds.
NTFY_TOPIC_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
NTFY_TOPIC_ERROR = (
    "Notification topic may only contain letters, digits, '-' and '_' "
    "(up to 64 characters)"
)


def generate_ntfy_topic():
    """A fresh random topic for a first run. token_urlsafe()'s alphabet is
    exactly NTFY_TOPIC_PATTERN's, and 3 + 32 characters stays well inside its
    64-character limit."""
    return "ik-" + secrets.token_urlsafe(24)


def build_config(payload):
    """Validate a /setup POST body and assemble it into config.json's schema."""
    def require_str(key, label):
        val = payload.get(key)
        if not isinstance(val, str) or not val.strip():
            raise ValueError(f"{label} is required")
        return val.strip()

    def to_int_list(values, label):
        try:
            return [int(v) for v in values]
        except (TypeError, ValueError):
            raise ValueError(f"{label} must be numeric IDs")

    profile_number = require_str("profile_number", "PKK number")
    ntfy_topic = require_str("ntfy_topic", "Notification topic")
    if not NTFY_TOPIC_PATTERN.match(ntfy_topic):
        raise ValueError(NTFY_TOPIC_ERROR)

    search_mode = payload.get("search_mode", "multi")
    if search_mode not in ("single", "multi"):
        raise ValueError("Choose a supported search mode")

    organization_ids = payload.get("organization_ids")
    if not isinstance(organization_ids, list) or not organization_ids:
        raise ValueError("Pick at least one WORD center")

    organization_ids = to_int_list(organization_ids, "WORD center IDs")

    if search_mode == "single":
        if len(organization_ids) != 1:
            raise ValueError("Single-center mode requires exactly one WORD center")
    else:
        if len(organization_ids) > notifier.SEARCH_ORG_ID_COUNT:
            raise ValueError(
                f"Pick at most {notifier.SEARCH_ORG_ID_COUNT} WORD centers "
                "— the site's search only accepts that many at a time"
            )

    # Keep the user's selections for both search modes. organization_ids remains
    # the active selection consumed by notifier.py; these two fields are UI
    # memory only, so switching single <-> multi never destroys the other mode's
    # selection. Old configs migrate from the active organization_ids.
    single_organization_id = payload.get("single_organization_id")
    if single_organization_id in (None, ""):
        single_organization_id = organization_ids[0]
    try:
        single_organization_id = int(single_organization_id)
    except (TypeError, ValueError):
        raise ValueError("Single-center WORD center ID must be numeric")

    multi_organization_ids = payload.get("multi_organization_ids")
    if multi_organization_ids is None:
        multi_organization_ids = list(organization_ids)
    if not isinstance(multi_organization_ids, list):
        raise ValueError("Multi-center WORD center IDs must be a list")
    multi_organization_ids = list(dict.fromkeys(
        to_int_list(multi_organization_ids, "Multi-center WORD center IDs")
    ))
    if len(multi_organization_ids) > notifier.SEARCH_ORG_ID_COUNT:
        raise ValueError(
            f"Pick at most {notifier.SEARCH_ORG_ID_COUNT} WORD centers "
            "for multi-center mode"
        )

    # The active mode is authoritative when Settings is saved.
    if search_mode == "single":
        single_organization_id = organization_ids[0]
    else:
        multi_organization_ids = list(dict.fromkeys(organization_ids))

    exam_types = payload.get("exam_types")
    if not isinstance(exam_types, list) or not exam_types or not set(exam_types) <= set(EXAM_TYPE_CHOICES):
        raise ValueError("Pick at least one exam type")

    try:
        category = int(payload.get("category", 5))
    except (TypeError, ValueError):
        raise ValueError("Category must be a number")

    try:
        poll_interval_seconds = int(
            payload.get("poll_interval_seconds", notifier.DEFAULT_POLL_INTERVAL_SECONDS)
        )
    except (TypeError, ValueError):
        raise ValueError("Check frequency must be a number")
    if not notifier.MIN_POLL_INTERVAL_SECONDS <= poll_interval_seconds <= notifier.MAX_POLL_INTERVAL_SECONDS:
        raise ValueError(
            f"Check frequency must be between {notifier.MIN_POLL_INTERVAL_SECONDS} and "
            f"{notifier.MAX_POLL_INTERVAL_SECONDS} seconds"
        )

    try:
        earliest_slot_hour = int(payload.get("earliest_slot_hour", 0))
        latest_slot_hour = int(payload.get("latest_slot_hour", 24))
    except (TypeError, ValueError):
        raise ValueError("Preferred time window must be numbers")
    if not (0 <= earliest_slot_hour < latest_slot_hour <= 24):
        raise ValueError("Preferred time window must be a valid range between 00:00 and 24:00")

    current_slot_date = require_str("current_slot_date", "Current slot date")
    # Must be ISO: notifier.is_urgent() feeds this straight to
    # datetime.fromisoformat() on every check that finds a slot. An
    # unvalidated value (e.g. "05/12/2026") saved fine here, then raised
    # inside the poll loop where loop()'s except-Exception swallowed it —
    # freezing the dashboard on its last status with nothing to explain why.
    try:
        parsed_current_slot = datetime.fromisoformat(current_slot_date).date()
    except ValueError:
        raise ValueError("Current slot date must be a date like 2026-09-14")

    search_start = payload.get("search_start_date", "")
    if search_start not in (None, ""):
        if not isinstance(search_start, str):
            raise ValueError("Earliest acceptable exam date must be a date like 2026-09-14")
        try:
            parsed_search_start = date.fromisoformat(search_start)
        except ValueError:
            raise ValueError("Earliest acceptable exam date must be a date like 2026-09-14")
        today = datetime.now().date()
        minimum = today + timedelta(days=notifier.SEARCH_START_MIN_DAYS_AHEAD)
        target_month = today.month - 1 + 6
        max_year = today.year + target_month // 12
        max_month = target_month % 12 + 1
        maximum = date(
            max_year,
            max_month,
            min(today.day, calendar.monthrange(max_year, max_month)[1]),
        )

        if parsed_search_start < minimum:
            raise ValueError("Earliest acceptable exam date must be at least 2 days from today")
        if parsed_search_start > maximum:
            raise ValueError("Earliest acceptable exam date must be within the next 6 months")
        if parsed_search_start >= parsed_current_slot:
            raise ValueError("Earliest acceptable exam date must be before the current booking date")
    else:
        search_start = ""

    # Keep the optional earliest acceptable date separately for both search
    # modes. search_start_date remains the active value consumed by notifier.py;
    # these two fields are UI memory, mirroring the per-mode WORD-center memory.
    # Old configs migrate the active search_start_date only to the mode that was
    # active when saved, leaving the other mode empty.
    single_search_start_date = payload.get("single_search_start_date")
    multi_search_start_date = payload.get("multi_search_start_date")

    if single_search_start_date is None:
        single_search_start_date = search_start if search_mode == "single" else ""
    if multi_search_start_date is None:
        multi_search_start_date = search_start if search_mode == "multi" else ""

    for remembered_date in (single_search_start_date, multi_search_start_date):
        if not isinstance(remembered_date, str):
            raise ValueError("Earliest acceptable exam date must be a date like 2026-09-14")
        if remembered_date:
            try:
                date.fromisoformat(remembered_date)
            except ValueError:
                raise ValueError("Earliest acceptable exam date must be a date like 2026-09-14")

    # The active mode is authoritative when Settings is saved.
    if search_mode == "single":
        single_search_start_date = search_start
    else:
        multi_search_start_date = search_start

    login_method = payload.get("login_method", "mobywatel")
    if login_method not in supported_login_methods():
        raise ValueError("Choose a supported authentication method")
    pz_username = (payload.get("pz_username") or "").strip()
    if login_method == "profil_zaufany" and not pz_username:
        raise ValueError("Profil Zaufany username is required")
    config = {
        "login_method": login_method,
        "pz_username": pz_username,
        "search_mode": search_mode,
        "organization_ids": organization_ids,
        "single_organization_id": single_organization_id,
        "multi_organization_ids": multi_organization_ids,
        "category": category,
        "profile_number": profile_number,
        "exam_types": exam_types,
        "ntfy_topic": ntfy_topic,
        "current_slot_date": current_slot_date,
        "search_start_date": search_start,
        "single_search_start_date": single_search_start_date,
        "multi_search_start_date": multi_search_start_date,
        "poll_interval_seconds": poll_interval_seconds,
        "earliest_slot_hour": earliest_slot_hour,
        "latest_slot_hour": latest_slot_hour,
        "phone_alerts": bool(payload.get("phone_alerts", True)),
        "phone_alerts_relogin": bool(payload.get("phone_alerts_relogin", True)),
        # Recovery is part of the selected authentication flow rather than a
        # wizard preference: mObywatel reopens the QR screen, while Profil
        # Zaufany performs its automatic credential + SMS login.
        "auto_refresh_chrome": True,
        # Only Profil Zaufany can relogin without visible interaction. Keep
        # headed mode as the default and ignore this setting for mObywatel,
        # whose QR code must remain visible for a person to scan.
        "headless_pz_login": bool(payload.get("headless_pz_login", False)),
        "auto_open_browser": bool(payload.get("auto_open_browser", True)),
    }
    # Both experimental, off-by-default — see booking_launch.trigger_open_browser()/
    # booking.reschedule. auto_confirm_reschedule is meaningless without
    # auto_select_slot (trigger_open_browser() only ever passes
    # --confirm-reschedule alongside --target-slot), so it's enforced here too
    # rather than trusting the wizard's own JS-side dependent-toggle dimming —
    # a payload built by hand or by stale JS shouldn't be able to persist that
    # combination.
    auto_select_slot = bool(payload.get("auto_select_slot", False))
    config["auto_select_slot"] = auto_select_slot
    config["auto_confirm_reschedule"] = auto_select_slot and bool(
        payload.get("auto_confirm_reschedule", False)
    )
    return config


STALE_PZ_CREDENTIAL_WARNING = (
    "The new Profil Zaufany account was saved, but the previous credential "
    "could not be removed from the operating-system credential store."
)
RESET_CREDENTIAL_WARNING = (
    "Local account data was reset, but the saved Profil Zaufany credential "
    "could not be removed from the operating-system credential store."
)


def save_settings(previous, config):
    """Save the Settings or login form, built on `previous`, unless config.json has
    changed since: a booking may have moved the date or stopped auto-confirm.
    Raises OSError if nothing was saved.

    Turning auto-confirm on also means the user has checked an unclear
    booking. Both happen under the lock turn_off_auto_confirm() takes, so a
    poll can't switch it off again in between.
    """
    with fileio.exclusive(notifier.CONFIG_FILE):
        if (notifier.load_object(notifier.CONFIG_FILE) or {}) != previous:
            raise OSError("config.json changed while the form was being saved")
        notifier.save_json(notifier.CONFIG_FILE, config)
        if config.get("auto_confirm_reschedule") and not previous.get("auto_confirm_reschedule"):
            try:
                open_logged_in_browser.clear_unresolved_booking()
            except OSError:
                notifier.save_json(notifier.CONFIG_FILE, previous)
                raise


def persist_settings_credentials(previous, config, password, *, store=None,
                                 save_config=None, logger=None):
    """Safely order PZ credential migration and config persistence."""
    store = store or credential_store.SecureCredentialStore()
    save_config = save_config or (
        lambda value: notifier.save_json(notifier.CONFIG_FILE, value)
    )
    logger = logger or AppHandler.logger
    old_username = (previous.get("pz_username") or "").strip()
    new_username = (config.get("pz_username") or "").strip()
    old_present = bool(previous.get("pz_credential_present") and old_username)
    same_account = old_present and old_username == new_username

    if config["login_method"] == "profil_zaufany":
        if password:
            store.save(new_username, password)
            config["pz_credential_present"] = True
        elif same_account:
            config["pz_credential_present"] = True
        else:
            raise credential_store.CredentialNotFound(
                "Profil Zaufany password is required."
            )
    elif old_present:
        # Switching methods intentionally retains the PZ credential.
        config["pz_username"] = old_username
        config["pz_credential_present"] = True

    save_config(config)
    if (config["login_method"] == "profil_zaufany" and old_present and
            old_username != new_username):
        try:
            store.delete(old_username)
        except credential_store.CredentialStorageUnavailable:
            logger.warning("outcome=stale_pz_credential_cleanup_failed")
            return STALE_PZ_CREDENTIAL_WARNING
    return None


def reset_account_state(config, *, store=None, config_file=None,
                        session_file=None, logger=None):
    """Clear local account state even if OS credential cleanup is unavailable."""
    store = store or credential_store.SecureCredentialStore()
    config_file = config_file or notifier.CONFIG_FILE
    session_file = session_file or notifier.SESSION_FILE
    logger = logger or AppHandler.logger
    warning = None
    if config.get("pz_username"):
        try:
            store.delete(config["pz_username"])
        except credential_store.CredentialStorageUnavailable:
            warning = RESET_CREDENTIAL_WARNING
            logger.warning("outcome=account_reset credential_cleanup=failed")
    # Retried on Windows, where a poll reading either file at that moment
    # blocks the delete; a half-done reset would leave the old session behind.
    fileio.unlink(config_file)
    # Under the session guard, so a poll's cookie write-back that already
    # checked the file can't recreate it after the delete.
    with fileio.exclusive(session_file):
        fileio.unlink(session_file)
    logger.info("outcome=account_reset")
    return warning


BOOKING_CONFIG_KEYS = {"organization_ids", "category", "profile_number", "exam_types",
                       "ntfy_topic", "current_slot_date"}


def config_is_complete(config):
    return BOOKING_CONFIG_KEYS <= set(config)


def pkk_category_id(category_code):
    for c in CATEGORIES:
        if c.get("code") == category_code:
            return c["id"]
    return None


def build_pkk_prefill():
    """Best-effort prefill for the first-run wizard: looks up the account's
    PKK profile(s) via the session the login screen just captured (see
    client.fetch_pkk_profiles), so the wizard can offer a ready-made
    "PKK number — category" pick instead of asking for both blind. Drops
    any profile whose categoryName doesn't map to a known category id
    rather than guessing; if that empties the list, the wizard's normal
    manual-entry fields are all that's shown, same as before this existed.
    """
    session = notifier.load_object(notifier.SESSION_FILE)
    if session is None:
        return []
    prefill = []
    for p in client.fetch_pkk_profiles(session):
        category_id = pkk_category_id(p["categoryName"])
        if category_id is None:
            continue
        prefill.append({"pkkNumber": p["pkkNumber"], "categoryId": category_id, "categoryCode": p["categoryName"]})
    return prefill


def render_wizard(existing_config=None, pkk_profiles=None):
    centers_json = json.dumps(WORD_CENTERS, ensure_ascii=False).replace("</", "<\\/")
    page = WIZARD_PAGE.replace("__CENTERS_JSON__", centers_json)
    page = page.replace("__CENTER_COUNT__", str(len(WORD_CENTERS)))
    categories_json = json.dumps(CATEGORIES, ensure_ascii=False).replace("</", "<\\/")
    page = page.replace("__CATEGORIES_JSON__", categories_json)
    pkk_profiles_json = json.dumps(pkk_profiles or [], ensure_ascii=False).replace("</", "<\\/")
    page = page.replace("__PKK_PROFILES_JSON__", pkk_profiles_json)
    ntfy_topic = existing_config["ntfy_topic"] if existing_config else generate_ntfy_topic()
    # Delivered as JSON into a <script>, like every other value on this page,
    # rather than substituted into a value="..." attribute. A config.json
    # written before build_config() validated this field (or edited by hand)
    # could otherwise carry a quote and close the attribute, turning a stored
    # topic into script in the settings page.
    ntfy_topic_json = json.dumps(ntfy_topic, ensure_ascii=False).replace("</", "<\\/")
    page = page.replace("__NTFY_TOPIC_JSON__", ntfy_topic_json)
    existing_json = (
        json.dumps(existing_config, ensure_ascii=False).replace("</", "<\\/")
        if existing_config else "null"
    )
    page = page.replace("__EXISTING_CONFIG_JSON__", existing_json)
    page = page.replace("__ALARM_JSON__", json.dumps({"configured": alarm_transport.configured()}))
    return for_service_mode(page).encode("utf-8")


class AppHandler(guard.LocalRequestGuardMixin, http.server.BaseHTTPRequestHandler):
    # Every mutating endpoint below acts on the request alone (no reply the
    # caller has to read), and /settings renders config.json into a page, so
    # both verbs are gated on web.guard's Host/Origin/Content-Type checks -
    # see that module's docstring for the two attacks this closes.
    guard_port = PORT

    logger = None
    dash_status = None
    wake_event = None

    def log_message(self, format, *args):
        pass

    def _send(self, code, body, content_type="text/html; charset=utf-8", private=False):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        if private:
            # Carries a live login code: never cache it or leak it onward.
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(body)
        self.wfile.flush()

    def _send_json(self, code, obj):
        self._send(code, json.dumps(obj).encode("utf-8"), "application/json")

    def _read_json_body(self):
        """Parse the request body as JSON. On bad JSON, send a 400 and return
        None so the caller can just `if payload is None: return`."""
        length = int(self.headers.get("Content-Length", 0) or 0)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            self._send_json(400, {"ok": False, "error": "Invalid request."})
            return None

    def _reply_outcome(self, outcome, messages, default="Done."):
        """Send the standard {ok, action, message} reply for a trigger_*
        outcome. `messages` is keyed on the launch module's TRIGGER_* constants."""
        self._send_json(200, {"ok": True, "action": outcome, "message": messages.get(outcome, default)})

    @staticmethod
    def _load_config_or_empty():
        return notifier.load_object(notifier.CONFIG_FILE) or {}

    def do_GET(self):
        if not self.guard_get():
            return
        if self.path in ("/", "/index.html"):
            config = self._load_config_or_empty()
            if config_is_complete(config):
                self._send(200, for_service_mode(DASHBOARD_PAGE))
            elif not notifier.SESSION_FILE.exists():
                # First run, not logged in yet: get the QR login out of the
                # way first so the wizard that follows can prefill the PKK
                # number/category instead of asking for them blind.
                self._send(200, for_service_mode(LOGIN_PAGE))
            else:
                self._send(200, render_wizard(pkk_profiles=build_pkk_prefill()))
        elif self.path == "/setup":
            # The login screen's "skip" link, and a stable direct URL: the
            # plain wizard with no PKK prefill, regardless of session state.
            self._send(200, render_wizard())
        elif self.path == "/settings":
            # Same prefill as first-run "/": build_pkk_prefill() already
            # returns [] when session.json is missing, so this is a safe
            # unconditional call, not a behavior change for a session-less
            # settings visit.
            pkk_profiles = build_pkk_prefill()
            config = self._load_config_or_empty()
            # The login screen saves a config with only the login method in it.
            existing = config if "ntfy_topic" in config else None
            self._send(200, render_wizard(existing, pkk_profiles=pkk_profiles))
        elif self.path == "/login-status":
            self._send_json(200, {
                "ready": notifier.SESSION_FILE.exists(),
                "in_progress": auth_launch.auto_refresh_in_progress(),
            })
        elif self.path == "/status.json":
            data = notifier.STATUS_FILE.read_bytes() if notifier.STATUS_FILE.exists() else dashboard_server.EMPTY_STATUS
            self._send(200, data, "application/json")
        elif self.path == qr_push.MOBYWATEL_PAGE_PATH:
            # The mObywatel login push lands here; this opens the
            # phone's mObywatel app on the code the relogin browser shows.
            link = qr_push.current_link(MOBYWATEL_CODE_FILE)
            self._send(200, qr_push.open_app_page(link), private=True)
        else:
            self._send(404, b"not found", "text/plain")

    def do_POST(self):
        if sms_webhook.is_webhook_path(self.path):
            # The phone's Shortcuts automation: no browser, so no Origin, and
            # it posts the SMS as plain text. The secret token, not the JSON
            # Content-Type, is what keeps cross-site requests out here, so
            # only the Host check applies.
            if self.guard_get():
                self._handle_pz_sms()
            return
        if not self.guard_post():
            return
        if self.path == "/setup":
            self._handle_setup()
        elif self.path == "/login-start":
            self._handle_login_start()
        elif self.path == "/shutdown":
            self._send_json(200, {"ok": True})
            os._exit(0)
        elif self.path == "/manual-login":
            self._handle_manual_login()
        elif self.path == "/relogin-now":
            self._handle_relogin_now()
        elif self.path == "/relogin-restart":
            self._handle_relogin_restart()
        elif self.path == "/pause":
            self._set_paused(True)
        elif self.path == "/resume":
            payload = self._read_json_body()
            if payload is not None:
                self._set_paused(False, resume_choice=payload.get("expired_rate_limit_choice"))
        elif self.path == "/test-push":
            self._handle_test_push()
        elif self.path == "/test-alarm":
            self._handle_test_alarm()
        elif self.path == "/reset-account":
            self._handle_reset_account()
        elif self.path == "/pair-google-messages":
            self._handle_pair_google_messages()
        elif self.path == "/test-google-messages":
            self._handle_test_google_messages()
        else:
            self._send(404, b"not found", "text/plain")

    def _handle_pz_sms(self):
        """The phone forwards a Profil Zaufany SMS here (auth.sms_webhook).

        The token comes in the path (POST /pz-sms/<token>, one link to paste
        into Shortcuts) or as a Bearer header; the endpoint exists only while
        it is configured. The body is the SMS as plain text, or JSON with a
        "text" field. Only the code and the SMS timestamp are kept; neither
        the text, the code nor the path is logged.
        """
        if not sms_webhook.configured():
            self._send(404, b"not found", "text/plain")
            return
        if not sms_webhook.authorized_request(self.path, self.headers.get("Authorization")):
            AppHandler.logger.info("outcome=pz_sms_rejected detail=unauthorized")
            self._send_json(401, {"ok": False, "error": "Unauthorized."})
            return
        try:
            length = int(self.headers.get("Content-Length", 0) or 0)
        except ValueError:
            length = -1
        if length < 0:
            # rfile.read(-1) would read until the client closes the socket.
            self._send_json(400, {"ok": False, "error": "Bad Content-Length."})
            return
        if length > sms_webhook.MAX_BODY_BYTES:
            self._send_json(413, {"ok": False, "error": "Too large."})
            return
        raw = self.rfile.read(length) if length else b""
        text = sms_webhook.text_from_body(raw, self.headers.get("Content-Type"))
        try:
            result = sms_webhook.record_sms(text)
        except OSError:
            AppHandler.logger.warning("outcome=pz_sms_store_failed")
            self._send_json(500, {"ok": False, "error": "Could not store the code."})
            return
        if result != sms_webhook.STORED:
            AppHandler.logger.info("outcome=pz_sms_ignored detail=not_a_pz_sms")
            self._send_json(422, {"ok": False, "error": "Not a Profil Zaufany SMS."})
            return
        AppHandler.logger.info("outcome=pz_sms_received")
        self._send_json(200, {"ok": True})

    def _set_paused(self, paused, resume_choice=None):
        """Apply pause/resume immediately and keep the dashboard in sync.

        If a server rate-limit expired while checking was deliberately paused,
        the first Resume request asks the UI to choose between one immediate
        check and a normal fresh polling interval.  We stay paused until that
        choice arrives, so merely opening the prompt cannot consume a request.
        """
        if not paused:
            # Covers both a running process and restart-after-expiry: make the
            # wall-clock expiry visible before deciding whether Resume needs a
            # choice.  clear_expired_rate_limit_status() records the pending
            # choice when the persisted pause flag is still active.
            AppHandler.dash_status["paused"] = notifier.is_paused()
            notifier.clear_expired_rate_limit_status(AppHandler.dash_status)
            pending = bool(AppHandler.dash_status.get("expired_rate_limit_pending_choice"))
            if pending and resume_choice not in ("check_now", "wait"):
                notifier.save_status(AppHandler.dash_status)
                self._send_json(200, {
                    "ok": True,
                    "paused": True,
                    "action": "expired_rate_limit_choice",
                    "expired_at": AppHandler.dash_status.get("expired_rate_limit_at"),
                })
                return

        notifier.set_paused(paused)
        AppHandler.dash_status["paused"] = paused

        if not paused:
            if resume_choice == "check_now":
                AppHandler.dash_status["force_check_now"] = True
            AppHandler.dash_status.pop("expired_rate_limit_pending_choice", None)
            AppHandler.dash_status.pop("expired_rate_limit_at", None)
            notifier.clear_expired_rate_limit_status(AppHandler.dash_status)

        # Publish the complete state *before* waking the poll thread.  FINAL7
        # woke first and only then wrote force_check_now / saved status, which
        # left a real race where the poller could observe a half-applied Resume
        # and go back to sleep until an obsolete deadline.
        notifier.save_status(AppHandler.dash_status)
        AppHandler.wake_event.set()
        self._send_json(200, {"ok": True, "paused": paused, "action": resume_choice or "updated"})

    def _handle_manual_login(self):
        """Backing handler for the 'Open browser' button: probes the session
        live and either opens a fresh Chrome relogin -- QR or Profil Zaufany,
        per the configured login_method (manually retrying past any
        automatic cooldown, but preserving a live login already in
        progress) -- or a plain logged-in browser tab. auto_click=False here
        on purpose: this button is for opening
        the site or troubleshooting, not for the reschedule flow, so unlike
        the automatic urgent-slot-hit trigger it must NOT click through to
        the date-picker — it should just land on the site, logged in.
        """
        config = self._load_config_or_empty()
        if check_session_valid():
            outcome = booking_launch.trigger_open_browser(AppHandler.logger, config, auto_click=False)
            messages = {
                booking_launch.TRIGGER_LAUNCHED: "Session looks valid — opening a logged-in browser tab.",
                booking_launch.TRIGGER_ALREADY_RUNNING: "A logged-in browser tab is already open.",
                booking_launch.TRIGGER_DISABLED: "Session looks valid, but auto_open_browser is turned off in Settings.",
                booking_launch.TRIGGER_LAUNCH_FAILED: "Session looks valid, but the browser failed to launch — check the log.",
                booking_launch.TRIGGER_NO_BROWSER: "Session looks valid, but no Chrome, Edge, or other "
                    "Chromium-based browser was found on this machine — install one to continue.",
            }
        else:
            login_method = config.get("login_method", "mobywatel")
            outcome = auth_launch.trigger_auto_refresh(
                AppHandler.logger, config, force=True, notify_phone=False
            )
            kind = _login_kind(login_method)
            already_running = (
                "A Profil Zaufany login is already running — give it a moment to finish."
                if login_method == "profil_zaufany"
                else "A QR login is already open — finish scanning there."
            )
            messages = {
                auth_launch.TRIGGER_LAUNCHED: f"Session looks expired — opening Chrome for a fresh {kind}.",
                auth_launch.TRIGGER_MANUAL_RETRY_LAUNCHED: f"Session looks expired — opening Chrome for a fresh {kind}.",
                auth_launch.TRIGGER_ALREADY_RUNNING: already_running,
                auth_launch.TRIGGER_BACKOFF_ACTIVE: "Automatic relogin is cooling down; use this button to retry now.",
                auth_launch.TRIGGER_DISABLED: "Session looks expired, but auto_refresh_chrome is turned off in Settings.",
                auth_launch.TRIGGER_LAUNCH_FAILED: "Session looks expired, but Chrome failed to launch — check the log.",
                auth_launch.TRIGGER_NO_BROWSER: "Session looks expired, but no Chrome, Edge, or other "
                    "Chromium-based browser was found on this machine — install one to continue.",
            }
        self._reply_outcome(outcome, messages)

    def _handle_relogin_now(self):
        """Backing handler for Settings' "Get new session now" button. Unlike
        _handle_manual_login(), this always forces a fresh login regardless
        of whether the current session still passes refresh - the whole
        point is resetting the ~hour estimate on demand, not recovering from
        a dead one.
        """
        config = self._load_config_or_empty()
        login_method = config.get("login_method", "mobywatel")
        prior_captured_at = None
        if notifier.SESSION_FILE.exists():
            try:
                prior_captured_at = notifier.load_json(notifier.SESSION_FILE).get("captured_at")
            except Exception:
                pass
        outcome = auth_launch.trigger_auto_refresh(AppHandler.logger, config, force=True, notify_phone=False)
        if outcome in (auth_launch.TRIGGER_LAUNCHED, auth_launch.TRIGGER_MANUAL_RETRY_LAUNCHED):
            threading.Thread(
                target=_wait_for_relogin_and_wake,
                args=(prior_captured_at, AppHandler.wake_event),
                daemon=True,
            ).start()
        kind = _login_kind(login_method)
        already_running = (
            "A Profil Zaufany login is already running — give it a moment to finish."
            if login_method == "profil_zaufany"
            else "A QR login is already open — finish scanning there."
        )
        messages = {
            auth_launch.TRIGGER_LAUNCHED: f"Opening Chrome for a fresh {kind}.",
            auth_launch.TRIGGER_MANUAL_RETRY_LAUNCHED: f"Opening Chrome for a fresh {kind}.",
            auth_launch.TRIGGER_ALREADY_RUNNING: already_running,
            auth_launch.TRIGGER_BACKOFF_ACTIVE: "Automatic relogin is cooling down; retry is available now.",
            auth_launch.TRIGGER_DISABLED: "auto_refresh_chrome is turned off in Settings.",
            auth_launch.TRIGGER_LAUNCH_FAILED: "Chrome failed to launch — check the log.",
            auth_launch.TRIGGER_NO_BROWSER: "No Chrome, Edge, or other Chromium-based browser was found "
                "on this machine — install one to continue.",
        }
        self._reply_outcome(outcome, messages)

    def _handle_relogin_restart(self):
        """Explicit recovery for a forgotten, still-running login (QR or
        Profil Zaufany, per the configured login_method).

        The helper cooperatively closes its own browser before a replacement
        starts. A failed or unverifiable shutdown is reported without opening
        a second Chrome against the same profile/debug port.
        """
        config = self._load_config_or_empty()
        login_method = config.get("login_method", "mobywatel")
        prior_captured_at = None
        if notifier.SESSION_FILE.exists():
            try:
                prior_captured_at = notifier.load_json(notifier.SESSION_FILE).get("captured_at")
            except Exception:
                pass
        outcome = auth_launch.restart_auto_refresh(AppHandler.logger, config)
        if outcome == auth_launch.TRIGGER_RESTART_LAUNCHED:
            threading.Thread(
                target=_wait_for_relogin_and_wake,
                args=(prior_captured_at, AppHandler.wake_event),
                daemon=True,
            ).start()
        kind = _login_kind(login_method)
        messages = {
            auth_launch.TRIGGER_RESTART_LAUNCHED: f"The previous {kind} closed — opening a fresh one.",
            auth_launch.TRIGGER_RESTART_UNAVAILABLE: f"That older {kind} cannot be restarted safely. Close its Chrome window, then try again.",
            auth_launch.TRIGGER_SHUTDOWN_FAILED: f"The existing {kind} did not close. No second browser was opened.",
            auth_launch.TRIGGER_ALREADY_RUNNING: f"A {kind} is still running. No second browser was opened.",
            auth_launch.TRIGGER_DISABLED: "auto_refresh_chrome is turned off in Settings.",
            auth_launch.TRIGGER_LAUNCH_FAILED: f"The old {kind} closed, but Chrome failed to relaunch — check the log.",
            auth_launch.TRIGGER_NO_BROWSER: "No Chrome, Edge, or other Chromium-based browser was found on this machine — install one to continue.",
        }
        self._reply_outcome(outcome, messages)

    def _handle_login_start(self):
        """Backs the login screen's button: launches Chrome for the chosen
        login method (QR scan for mObywatel, username/password + SMS code
        for Profil Zaufany) before any config exists yet. force=True is a
        deliberate retry that bypasses automatic cooldown, but retains a
        live login already in progress.
        """
        payload = self._read_json_body()
        if payload is None:
            return
        method = payload.get("login_method", "mobywatel")
        if container_pz_mode():
            method = "profil_zaufany"
        if method not in supported_login_methods():
            self._send_json(400, {"ok": False, "error": "Unsupported authentication method."})
            return
        previous = self._load_config_or_empty()
        config = {**previous, "login_method": method}
        if container_pz_mode():
            apply_container_pz(config)
        elif method == "profil_zaufany":
            username = (payload.get("pz_username") or "").strip()
            password = payload.get("pz_password")
            if not username or not isinstance(password, str) or not password:
                self._send_json(400, {"ok": False, "error": "Profil Zaufany credentials are required."})
                return
            try:
                credential_store.SecureCredentialStore().save(username, password)
            except credential_store.CredentialStorageUnavailable:
                self._send_json(503, {"ok": False, "error": "Secure credential storage is unavailable."})
                return
            config["pz_username"] = username
            config["pz_credential_present"] = True
        try:
            save_settings(previous, config)
        except OSError as exc:
            AppHandler.logger.warning("outcome=settings_not_saved detail=%a", str(exc))
            self._send_json(503, {"ok": False, "error": "Could not save settings. Try again."})
            return
        outcome = auth_launch.trigger_auto_refresh(AppHandler.logger, config, force=True, notify_phone=False)
        kind = _login_kind(method)
        already_running = (
            "A Profil Zaufany login is already running — give it a moment to finish."
            if method == "profil_zaufany"
            else "A QR login is already open — finish scanning there."
        )
        messages = {
            auth_launch.TRIGGER_NO_BROWSER: "No Chrome, Edge, or other Chromium-based browser was found "
                "on this machine. Install one and try again.",
            auth_launch.TRIGGER_MANUAL_RETRY_LAUNCHED: f"Opening Chrome for a fresh {kind}.",
            auth_launch.TRIGGER_ALREADY_RUNNING: already_running,
            auth_launch.TRIGGER_BACKOFF_ACTIVE: "Automatic relogin is cooling down; retry is available now.",
            auth_launch.TRIGGER_LAUNCH_FAILED: "Could not open Chrome — try the manual option below.",
        }
        self._reply_outcome(outcome, messages, default=None)

    def _handle_setup(self):
        payload = self._read_json_body()
        if payload is None:
            return
        try:
            previous = self._load_config_or_empty()
            payload.setdefault("login_method", previous.get("login_method", "mobywatel"))
            payload.setdefault("pz_username", previous.get("pz_username", ""))
            if container_pz_mode():
                apply_container_pz(payload)
            # A booking moves current_slot_date while a Settings page may be
            # open. If the user left the date as the page loaded it, keep the
            # newer one: writing the old date back would let the next poll
            # book a second slot that is later than the one just booked.
            loaded_date = payload.get("loaded_current_slot_date")
            if (loaded_date and previous.get("current_slot_date")
                    and payload.get("current_slot_date") == loaded_date):
                payload["current_slot_date"] = previous["current_slot_date"]
            # The same for auto-confirm, which a booking with an unknown
            # outcome switches off: only a page that shows it as off may turn
            # it back on.
            if (payload.get("loaded_auto_confirm_reschedule")
                    and not previous.get("auto_confirm_reschedule")):
                payload["auto_confirm_reschedule"] = False
            config = build_config(payload)
            # Set by hand in config.json (docs/DOCKER.md) and not on the form,
            # so a save must carry it over or it falls back to its default.
            if "booking_standby" in previous:
                config["booking_standby"] = previous["booking_standby"]
        except ValueError as e:
            self._send_json(400, {"ok": False, "error": str(e)})
            return
        password = payload.get("pz_password")
        try:
            if container_pz_mode():
                # The password is a Docker secret; nothing to store here.
                save_settings(previous, config)
                warning = None
            else:
                warning = persist_settings_credentials(
                    previous, config, password,
                    save_config=lambda value: save_settings(previous, value))
        except credential_store.CredentialStorageUnavailable:
            self._send_json(503, {"ok": False, "error": "Secure credential storage is unavailable."})
            return
        except credential_store.CredentialNotFound as exc:
            self._send_json(400, {"ok": False, "error": str(exc)})
            return
        except OSError as exc:
            AppHandler.logger.warning("outcome=settings_not_saved detail=%a", str(exc))
            self._send_json(503, {"ok": False, "error": "Could not save settings. Try again."})
            return
        needs_login = not notifier.SESSION_FILE.exists()
        response = {"ok": True, "needs_login": needs_login}
        if warning:
            response["warning"] = warning
        self._send_json(200, response)
        if needs_login:
            AppHandler.logger.info("outcome=setup_complete detail=triggering_login")
        else:
            AppHandler.logger.info(
                "outcome=setup_complete detail=settings_saved_rescheduling_poll"
            )

        # Only an actual polling-interval change resets the local countdown.
        # Other Settings saves still wake the scheduler (so it can observe
        # fresh configuration) but must preserve the current countdown.
        previous_interval = previous.get(
            "poll_interval_seconds", notifier.DEFAULT_POLL_INTERVAL_SECONDS
        )
        new_interval = config.get(
            "poll_interval_seconds", notifier.DEFAULT_POLL_INTERVAL_SECONDS
        )
        if previous_interval != new_interval:
            AppHandler.dash_status["poll_interval_reset_to"] = float(new_interval)

        AppHandler.wake_event.set()

    def _handle_test_alarm(self):
        """Backs Settings' "Send test alarm": one emergency alarm that stops
        on Acknowledge, or on its own after alarm_transport.TEST_EXPIRE_SECONDS."""
        if not alarm_transport.configured():
            self._send_json(400, {"ok": False, "error": "The wake-up alarm is not set up."})
            return
        ok, _detail = alarm_transport.send(
            "info-kierowca: test alarm",
            "This is how a new reservation rings. Tap Acknowledge to stop it.",
            expire=alarm_transport.TEST_EXPIRE_SECONDS,
        )
        AppHandler.logger.info(f"outcome=test_alarm ok={ok}")
        if ok:
            self._send_json(200, {"ok": True, "message": "Test alarm sent. It rings every 30 seconds until you acknowledge it."})
        else:
            self._send_json(502, {"ok": False, "error": "Could not send the test alarm."})

    def _handle_test_push(self):
        """Backs the Alerts section's "Send test push" button. Takes the
        topic straight from the request body (not the saved config) so it
        works before the form has ever been saved, same as the readonly
        ntfy_topic field itself is populated client-side before any save.
        """
        payload = self._read_json_body()
        if payload is None:
            return
        topic = (payload.get("topic") or "").strip()
        if not topic:
            self._send_json(400, {"ok": False, "error": "No notification topic set yet."})
            return
        # Same charset build_config() enforces: this value goes straight into
        # the ntfy.sh URL path, so an unchecked one could address a different
        # path on that host entirely.
        if not NTFY_TOPIC_PATTERN.match(topic):
            self._send_json(400, {"ok": False, "error": NTFY_TOPIC_ERROR})
            return
        outcome = notifier.push_ntfy(
            AppHandler.logger, topic,
            "info-kierowca: test notification",
            "This is what a real alert will look like.",
            priority="default",
        )
        if outcome.ok:
            self._send_json(200, {"ok": True})
        else:
            self._send_json(502, {"ok": False, "error": outcome.detail, "reason": outcome.kind})

    def _handle_reset_account(self):
        """Backs the settings page's "Reset account" button: clears
        config.json and session.json so the app falls straight back to the
        login-first screen (see do_GET's "/" routing) instead of the user
        having to go find and delete those files by hand to switch accounts
        or recover from a broken setup.
        """
        warning = reset_account_state(self._load_config_or_empty())
        response = {"ok": True}
        if warning:
            response["warning"] = warning
        self._send_json(200, response)

    def _handle_pair_google_messages(self):
        try:
            auto_refresh_session.open_google_messages_pairing()
            self._send_json(200, {"ok": True, "status": "opened"})
        except Exception:
            self._send_json(503, {"ok": False, "status": "browser_unavailable"})

    def _handle_test_google_messages(self):
        try:
            provider = sms_provider.GoogleMessagesWebProvider("127.0.0.1", auto_refresh_session.DEFAULT_PORT)
            result = provider.get_latest_pz_code(time.time() - 300)
        except Exception:
            self._send_json(200, {"ok": False, "status": "messages_target_unavailable"})
            return
        success = result.status == "found"
        self._send_json(200, {"ok": success, "status": result.status})


class ThreadingServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    allow_reuse_address = dashboard_server.Server.allow_reuse_address
    daemon_threads = True


def run_internal_auto_refresh():
    """Dispatch target for the frozen-binary re-invocation in
    auth_launch.trigger_auto_refresh() — see its docstring for why this exists.
    """
    sys.argv = [arg for arg in sys.argv if arg != "--internal-auto-refresh"]
    auto_refresh_session.main()


def run_internal_open_browser():
    """Dispatch target for the frozen-binary re-invocation in
    booking_launch.trigger_open_browser() — see its docstring for why this exists.
    """
    sys.argv = [arg for arg in sys.argv if arg != "--internal-open-browser"]
    open_logged_in_browser.main()


def run_tls_smoke():
    """Minimal frozen-build check: make one verified HTTPS request and exit."""
    req = urllib.request.Request("https://example.com/", headers={"User-Agent": "ikw-tls-smoke"})
    with tls_transport.urlopen(req, timeout=15) as response:
        if response.status != 200:
            raise RuntimeError(f"TLS smoke request returned HTTP {response.status}")
    print(f"Verified HTTPS smoke passed ({tls_transport.trust_backend(req.full_url)}).")


def run_keyring_smoke():
    """Frozen-build smoke: secure backend support must be bundled and usable."""
    detail = credential_store.require_packaged_keyring_support()
    print(f"Secure keyring support passed ({detail}).")


def fail_startup(reason):
    """Show why the app can't start, then exit.

    The release binary has no console, and notifier.notify() does nothing on
    Windows, so there the reason goes into a message box. sys.stderr is None
    exactly when there is no console to print to.
    """
    if sys.stderr is not None:
        print(f"Can't start: {reason}", file=sys.stderr)
    if sys.platform != "win32":
        notifier.notify("info-kierowca: can't start", reason, "critical")
    elif sys.stderr is None:
        import ctypes

        # MB_ICONERROR | MB_SETFOREGROUND
        ctypes.windll.user32.MessageBoxW(None, reason, "info-kierowca: can't start", 0x10 | 0x10000)
    sys.exit(1)


def check_storage():
    """Stop with an explanation if the config or state directory is unusable.

    Typically one created by another account or "as administrator" (#122).
    Falling back to a different directory would split the lock files that
    prevent a second login or booking, so this only reports it.
    """
    for directory, files in (
        (CONFIG_DIR, (notifier.CONFIG_FILE, notifier.SESSION_FILE)),
        (STATE_DIR, (notifier.STATUS_FILE, notifier.LOG_FILE)),
    ):
        try:
            fileio.check_private_dir(directory, files)
        except OSError as e:
            fail_startup(
                f"This folder can't be used:\n{directory}\n\n{e}\n\n"
                "It may have been created by another account or by running the app as "
                "administrator. Rename the folder (this may need administrator rights), then "
                "start the app normally."
            )


def main():
    if "--internal-auto-refresh" in sys.argv:
        run_internal_auto_refresh()
        return
    if "--internal-open-browser" in sys.argv:
        run_internal_open_browser()
        return
    if "--internal-tls-smoke" in sys.argv:
        run_tls_smoke()
        return
    if "--internal-keyring-smoke" in sys.argv:
        run_keyring_smoke()
        return

    if already_running():
        if not SERVICE_MODE:
            webbrowser.open(f"http://{HOST}:{PORT}/")
        return

    check_storage()
    logger = notifier.setup_logger()
    if SERVICE_MODE:
        drop_unsupported_login_method(logger)
    dash_status = notifier.load_status()
    AppHandler.logger = logger
    AppHandler.dash_status = dash_status

    stop_event = threading.Event()
    wake_event = threading.Event()
    AppHandler.wake_event = wake_event
    try:
        httpd = ThreadingServer((BIND_HOST, PORT), AppHandler)
    except OSError as e:
        # Another copy may have started since the check above (a double
        # double-click): show that one.
        if already_running():
            if not SERVICE_MODE:
                webbrowser.open(f"http://{HOST}:{PORT}/")
            return
        fail_startup(f"Port {PORT} can't be opened, it may be in use by another program.\n\n{e}")

    # Only once the port is ours, so a second copy never sends a search.
    poll_thread = threading.Thread(
        target=notifier.loop,
        args=(logger, dash_status, INTERVAL, stop_event, wake_event),
        daemon=True,
    )
    poll_thread.start()

    if SERVICE_MODE:
        # The container stops with SIGTERM. Leave serve_forever() through the
        # same path as Ctrl+C so the poll thread is told to stop.
        def terminate(_signum, _frame):
            raise KeyboardInterrupt

        signal.signal(signal.SIGTERM, terminate)
    else:
        webbrowser.open(f"http://{HOST}:{PORT}/")

    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop_event.set()
        httpd.shutdown()


if __name__ == "__main__":
    main()
