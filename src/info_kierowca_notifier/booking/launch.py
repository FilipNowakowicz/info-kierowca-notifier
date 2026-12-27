"""Launch and rate-limit the detached reschedule helper."""
import json
import os
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from info_kierowca_notifier.booking import reservation as open_logged_in_browser
from info_kierowca_notifier.browser import chrome
from info_kierowca_notifier.paths import (
    RESCHEDULE_CONFIRM_COOLDOWN_FILE,
    RESCHEDULE_LOG_FILE,
    SERVICE_MODE,
    SESSION_FILE,
)

TRIGGER_DISABLED = "disabled"
TRIGGER_NO_BROWSER = "no_chromium_browser"
TRIGGER_ALREADY_RUNNING = "already_running"
TRIGGER_LAUNCHED = "launched"
TRIGGER_LAUNCH_FAILED = "launch_failed"

OPEN_BROWSER_SCRIPT = Path(open_logged_in_browser.__file__)
OPEN_BROWSER_PORT = open_logged_in_browser.DEFAULT_PORT

# A booking Chrome launched by this process takes a few seconds to open its
# debug port, and until then _port_busy() says the port is free. The poll that
# cold-launches a booking calls ensure_booking_standby() straight after, which
# would then start a second Chrome on the same port and profile: that second
# window opens as another tab of the first, and the portal logs every tab out
# when a second one opens. So no standby starts this soon after a launch.
LAUNCH_SETTLE_SECONDS = 60
_last_launch = {"at": None}


def _note_launch():
    _last_launch["at"] = time.monotonic()


def _launched_recently():
    at = _last_launch["at"]
    return at is not None and time.monotonic() - at < LAUNCH_SETTLE_SECONDS

# How long after an attempted final-confirm click (see
# open_logged_in_browser.try_select_target_slot(), which writes
# RESCHEDULE_CONFIRM_COOLDOWN_FILE right before that click) trigger_open_browser()
# holds off passing --confirm-reschedule again. Without it, a confirm attempt
# whose own post-click verification timed out (so current_slot_date never got
# updated) could let the very next poll cycle attempt another confirm on some
# other nearby slot — a real reservation change, possibly to a worse date,
# before any human has had a chance to notice and step in. Not user-configurable
# — this is a safety margin, not a tunable.
RESCHEDULE_CONFIRM_COOLDOWN_SECONDS = 900


def confirm_reschedule_cooldown_active():
    """Whether a --confirm-reschedule attempt happened recently enough that
    trigger_open_browser() should hold off passing that flag again. Missing or
    unparseable RESCHEDULE_CONFIRM_COOLDOWN_FILE just means no recent attempt
    is known — not a hard stop, so a fresh install/state dir behaves as if the
    cooldown already elapsed.
    """
    try:
        raw = RESCHEDULE_CONFIRM_COOLDOWN_FILE.read_text(encoding="utf-8").strip()
        if raw.startswith("{"):
            raw = json.loads(raw)["attempted_at"]
        last = datetime.fromisoformat(raw)
    except (FileNotFoundError, ValueError, KeyError, TypeError, json.JSONDecodeError):
        return False
    # Compare instants, not wall-clock times: those jump an hour when the clocks
    # change, which ended the wait early. A file from an older version holds
    # local time without an offset, which timestamp() also reads correctly.
    elapsed = datetime.now(timezone.utc).timestamp() - last.timestamp()
    return elapsed < RESCHEDULE_CONFIRM_COOLDOWN_SECONDS


def _restrict_log_permissions(path):
    """Owner-only, like every other file this project writes under STATE_DIR.

    RESCHEDULE_LOG_FILE was created by a plain open(..., "a") and so inherited
    the umask (0644 on a typical desktop) while config.json, session.json,
    status.json and the diagnostic traces are all 0600. It records the exam
    slot being chased, the centre, and every abstention reason from the click
    helpers — not credentials, but not something to leave world-readable on a
    shared machine either. Best-effort: a failure here must never stop the
    launch it is only annotating.
    """
    if os.name != "posix":
        return
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def trigger_open_browser(logger, config, auto_click=True, target_hit=None):
    """Best-effort: launch booking.reservation so a pre-authenticated
    tab is already open by the moment the push notification lands — skips
    the login step that otherwise costs you the fastest-moving slots.

    Skipped if something's already answering on OPEN_BROWSER_PORT (its own
    dedicated debug port) so a slot that keeps reappearing under a new
    signature doesn't pile up duplicate Chrome windows — you'll just have
    the one from the first hit to work with.

    Same frozen-build re-invocation trick as trigger_auto_refresh() — see
    its docstring — since sys.executable is the bundled binary itself
    inside a PyInstaller build, not a Python interpreter that can run a
    loose .py file.

    auto_click=False (the manual "Open browser" button when the session is
    still valid) passes --no-auto-click through, so it just opens the
    logged-in tab without clicking through to the reschedule date-picker —
    that click-through is only wanted for the automatic urgent-slot-hit
    path, which keeps the default auto_click=True.

    target_hit, when given together with auto_click and config's
    experimental, default-off "auto_select_slot" flag, is one of
    run_check()'s hit_dicts (word/exam_type/datetime/places) — passed
    through as --target-slot JSON so booking.reservation can also try
    to expand that date's slot group, select the matching time radio
    button, and click through to the summary/review screen, past the plain
    date-picker screen.

    A second, separate, also default-off flag — config's
    "auto_confirm_reschedule" — additionally passes --confirm-reschedule,
    which (only once auto_select_slot has already landed on the summary
    screen, and only after booking.reservation itself re-verifies
    that screen matches the intended slot) clicks through the final
    "Potwierdź i przejdź dalej" confirm button — actually submitting the
    reservation change. auto_confirm_reschedule alone, without
    auto_select_slot, does nothing (no --target-slot means
    booking.reservation never reaches that screen to confirm on).
    UNVERIFIED against the live site as of 2026-07-20, by explicit user
    request that same day — see booking.reservation's own docstrings
    for exactly what it does and does not click, and the verification step
    that gates the final click. Both flags are omitted entirely (no
    --target-slot/--confirm-reschedule at all) whenever off, so a config
    predating this feature behaves identically to before.

    --confirm-reschedule is further gated by confirm_reschedule_cooldown_active()
    (see its own docstring) — even with auto_confirm_reschedule on, it's
    withheld (falling back to --target-slot alone, same as auto_select_slot
    without auto_confirm_reschedule) if a confirm attempt was made too
    recently, regardless of whether that attempt's own outcome is known.

    The launched subprocess's stdout/stderr go to RESCHEDULE_LOG_FILE
    (append mode) rather than DEVNULL — this is a
    detached, fire-and-forget launch with no other way for its outcome to
    reach anyone, and booking.reservation's own print()s are the only
    record of what an auto-triggered run actually did, especially the
    "couldn't verify automatically — check yourself" messages past the
    confirm click.

    Returns one of the TRIGGER_* outcome constants. No force option here
    (unlike trigger_auto_refresh) — forcing would mean launching a second
    Chrome on the same fixed debug port an already-open one is using, which
    is fragile rather than useful; if one's already open that's already the
    outcome a caller wants.
    """
    # The automatic flow follows auto_open_browser everywhere, the container
    # included: its Chromium runs headed on the Xvfb screen and the user can
    # watch it through the login viewer. The container's manual Open browser
    # button is the one exception: it never depended on that toggle there.
    disabled = not config.get("auto_open_browser", True) and (auto_click or not SERVICE_MODE)
    if disabled:
        return TRIGGER_DISABLED
    if not chrome.chrome_available():
        logger.info("outcome=open_browser_no_browser detail=no_chromium_found")
        return TRIGGER_NO_BROWSER
    if auto_click and target_hit is not None:
        standby = open_logged_in_browser.read_standby()
        if standby and standby.get("state") in open_logged_in_browser.STANDBY_ACCEPTING:
            return _hand_to_standby(logger, config, target_hit, standby)
    if _port_busy():
        logger.info("outcome=open_browser_skipped detail=already_running")
        return TRIGGER_ALREADY_RUNNING
    if getattr(sys, "frozen", False):
        cmd = [sys.executable, "--internal-open-browser"]
    else:
        if not OPEN_BROWSER_SCRIPT.exists():
            return TRIGGER_LAUNCH_FAILED
        cmd = [sys.executable, str(OPEN_BROWSER_SCRIPT)]
    if not auto_click:
        cmd.append("--no-auto-click")
    elif target_hit is not None:
        # The target WORD is needed even for the non-auto-select flow: search
        # mode only discovers the winner; reservation always opens that one
        # concrete centre through the portal's OneCenterExam path.
        cmd += ["--target-slot", json.dumps(target_hit)]
        if config.get("auto_select_slot", False):
            cmd.append("--auto-select-slot")
        if _arm_confirm(logger, config):
            cmd.append("--confirm-reschedule")
    # The child picks its own stream encoding (see reservation.main()); a
    # redirected file handle carries none, so it would otherwise inherit the
    # locale code page and crash on Polish text under e.g. CP1251 (#111).
    cmd.append("--utf8-output")
    if not _spawn(logger, cmd):
        if "--confirm-reschedule" in cmd:
            # No child exists, so nothing can have been submitted: drop the
            # gate armed above, or the retry would lose auto-confirm for
            # 15 minutes for no reason.
            open_logged_in_browser.release_confirm_cooldown()
        return TRIGGER_LAUNCH_FAILED
    _note_launch()
    logger.info("outcome=open_browser_launched")
    return TRIGGER_LAUNCHED


def _port_busy():
    try:
        urllib.request.urlopen(f"http://127.0.0.1:{OPEN_BROWSER_PORT}/json/version", timeout=1)
        return True
    except Exception:
        return False  # nothing listening on that port -> safe to launch


def _arm_confirm(logger, config):
    """Whether this attempt may create the reservation, arming the 15-minute
    gate when it may. Shared by the cold launch and the standby hand-over."""
    if not (config.get("auto_select_slot", False) and config.get("auto_confirm_reschedule", False)):
        return False
    try:
        unresolved = open_logged_in_browser.unresolved_booking()
    except OSError:
        unresolved = True
    if unresolved:
        logger.info("outcome=confirm_reschedule_skipped detail=booking_outcome_unresolved")
        return False
    if confirm_reschedule_cooldown_active():
        logger.info("outcome=confirm_reschedule_skipped detail=cooldown_active")
        return False
    # The cooldown is armed HERE, before the child exists — not by the
    # child right before its submit click, which is where it used to be
    # written. That left roughly a minute and a half (Chrome start,
    # /cases load, baseline capture, up to four 20s click waits) in
    # which the only thing standing between two concurrent confirm
    # flows was the port-9555 probe above — and that probe fails *open*
    # for the whole of Chrome's startup, so a second poll cycle in that
    # window happily launched a duplicate. Arming first means the
    # window is closed from the instant we decide to try.
    #
    # The cost is that a run which never reaches the submit click would
    # burn 15 minutes of confirm attempts for nothing, so
    # reschedule.try_select_target_slot() calls release_confirm_cooldown()
    # on every path that gives up before submitting. A crash between
    # here and there leaves the gate armed, which is the safe direction.
    if not open_logged_in_browser.record_confirm_cooldown("LAUNCHED"):
        logger.info("outcome=confirm_reschedule_skipped detail=cooldown_unwritable")
        return False
    return True


def _hand_to_standby(logger, config, target_hit, standby):
    """Give the hit to the waiting standby browser instead of a cold start.

    Same flags and the same confirm gate as the cold launch: the standby
    releases the gate itself if it gives up before the create click.

    A hand-over the standby has not picked up yet (it is still filling Krok 1)
    is not overwritten: the gate is already armed for it, so this hit would
    go over without confirm and nobody would release that gate.
    """
    if open_logged_in_browser.trigger_pending():
        logger.info("outcome=open_browser_skipped detail=standby_handover_pending")
        return TRIGGER_ALREADY_RUNNING
    confirm = _arm_confirm(logger, config)
    try:
        open_logged_in_browser.write_trigger(
            target_hit, config.get("auto_select_slot", False), confirm
        )
    except Exception as e:
        logger.info("outcome=open_browser_launch_failed detail=standby_handover %r", str(e))
        if confirm:
            open_logged_in_browser.release_confirm_cooldown()
        return TRIGGER_LAUNCH_FAILED
    logger.info(
        "outcome=open_browser_launched detail=standby state=%s confirm=%s",
        standby.get("state"), confirm,
    )
    return TRIGGER_LAUNCHED


def ensure_booking_standby(logger, config):
    """Start the pre-warmed booking browser if it should run and doesn't.

    Called after every poll that reached the portal with a working session.
    A browser already on the booking port (a booking left open for payment,
    or the manual Open browser) is left alone; the standby comes back once
    it is closed.
    """
    if not open_logged_in_browser.standby_enabled(config):
        return False
    if not SESSION_FILE.exists() or open_logged_in_browser.read_standby():
        return False
    if _launched_recently() or not chrome.chrome_available() or _port_busy():
        return False
    if getattr(sys, "frozen", False):
        cmd = [sys.executable, "--internal-open-browser"]
    else:
        if not OPEN_BROWSER_SCRIPT.exists():
            return False
        cmd = [sys.executable, str(OPEN_BROWSER_SCRIPT)]
    cmd += ["--standby", "--utf8-output"]
    if not _spawn(logger, cmd):
        return False
    _note_launch()
    logger.info("outcome=booking_standby_launched")
    return True


def _spawn(logger, cmd):
    logf = _open_reschedule_log(logger, cmd)
    try:
        subprocess.Popen(
            cmd,
            stdout=logf if logf is not None else subprocess.DEVNULL,
            stderr=subprocess.STDOUT if logf is not None else subprocess.DEVNULL,
            start_new_session=True,
        )
    except Exception as e:
        logger.info("outcome=open_browser_launch_failed detail=%r", str(e))
        return False
    finally:
        if logf is not None:
            try:
                logf.close()
            except OSError:
                pass  # The child has its own handle; this is only ours.
    return True


def _open_reschedule_log(logger, cmd):
    """Open RESCHEDULE_LOG_FILE for the child and write the launch header, or
    return None. Same as auth.launch: a missing or full log must not cost the
    user the browser for a slot they were just alerted about. Unbuffered, so
    nothing is left to flush (and fail) when it is closed after the launch.
    """
    try:
        RESCHEDULE_LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        logf = open(RESCHEDULE_LOG_FILE, "ab", buffering=0)
    except OSError as e:
        logger.warning("outcome=reschedule_log_unavailable detail=%a", str(e))
        return None
    try:
        _restrict_log_permissions(RESCHEDULE_LOG_FILE)
        header = f"\n--- {datetime.now().isoformat()} launching: {cmd!r} ---\n"
        logf.write(header.encode("utf-8", "backslashreplace"))
    except OSError as e:
        logger.warning("outcome=reschedule_log_unavailable detail=%a", str(e))
        try:
            logf.close()
        except OSError:
            pass
        return None
    return logf


