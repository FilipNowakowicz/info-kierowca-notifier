"""Launch and control the detached authentication helper."""
import os
import shutil
import subprocess
import sys
import time
from contextlib import ExitStack
from datetime import datetime
from pathlib import Path

from info_kierowca_notifier import fileio
from info_kierowca_notifier.auth import relogin_control
from info_kierowca_notifier.auth import session as auto_refresh_session
from info_kierowca_notifier.auth.diagnostics import open_log
from info_kierowca_notifier.auth.relogin_backoff import (
    MAX_CONSECUTIVE_AUTOMATIC_FAILURES,
    RetryBackoff,
)
from info_kierowca_notifier.browser import chrome
from info_kierowca_notifier.paths import (
    AUTO_REFRESH_LOG_FILE,
    AUTO_REFRESH_RESTART_REQUEST,
    RELOGIN_BACKOFF_FILE,
    SERVICE_MODE,
    ensure_state_dir,
)

AUTO_REFRESH_SCRIPT = Path(auto_refresh_session.__file__)
AUTO_REFRESH_LOCK = auto_refresh_session.LOCK_FILE


# Outcome vocabulary returned by the authentication launch/control functions.
# Named constants — rather than bare string literals
# re-spelled in the app module's login handlers — so the producer and every consumer
# key off one source; a renamed or added outcome is then a grep away instead of
# a silent fall-through to a generic message. TRIGGER_OUTCOMES is the full set
# of authentication outcomes.
TRIGGER_DISABLED = "disabled"
TRIGGER_NO_BROWSER = "no_chromium_browser"
TRIGGER_ALREADY_RUNNING = "already_running"
TRIGGER_BACKOFF_ACTIVE = "backoff_active"
TRIGGER_MANUAL_REQUIRED = "manual_required"
TRIGGER_LAUNCHED = "launched"
TRIGGER_MANUAL_RETRY_LAUNCHED = "manual_retry_launched"
TRIGGER_RESTART_LAUNCHED = "restart_launched"
TRIGGER_RESTART_UNAVAILABLE = "restart_unavailable"
TRIGGER_SHUTDOWN_FAILED = "shutdown_failed"
TRIGGER_LAUNCH_FAILED = "launch_failed"
TRIGGER_OUTCOMES = (
    TRIGGER_DISABLED,
    TRIGGER_NO_BROWSER,
    TRIGGER_ALREADY_RUNNING,
    TRIGGER_BACKOFF_ACTIVE,
    TRIGGER_MANUAL_REQUIRED,
    TRIGGER_LAUNCHED,
    TRIGGER_MANUAL_RETRY_LAUNCHED,
    TRIGGER_RESTART_LAUNCHED,
    TRIGGER_RESTART_UNAVAILABLE,
    TRIGGER_SHUTDOWN_FAILED,
    TRIGGER_LAUNCH_FAILED,
)


def automatic_relogin_paused(config):
    """Whether an automatic Profil Zaufany attempt would currently be
    refused outright by trigger_auto_refresh()'s consecutive-failure gate
    (TRIGGER_MANUAL_REQUIRED) -- without actually attempting one.

    Used by notifier.run_check() to surface this on the dashboard every
    tick, independent of whether that tick's own check happens to hit an
    auth failure: the underlying condition (RetryBackoff.consecutive_failures()
    past MAX_CONSECUTIVE_AUTOMATIC_FAILURES) doesn't change just because one
    tick's request happened to succeed, hit a network error, or land on a
    proactive-relogin check that never calls trigger_auto_refresh at all.
    Recomputing this fresh every tick (rather than latching a flag from
    trigger_auto_refresh()'s own return value) means it can't go stale.
    """
    if config.get("login_method") != "profil_zaufany":
        return False
    backoff = RetryBackoff(RELOGIN_BACKOFF_FILE)
    return backoff.consecutive_failures() >= MAX_CONSECUTIVE_AUTOMATIC_FAILURES


def trigger_auto_refresh(logger, config, force=False, notify_phone=True):
    """Best-effort: launch auth.session to relogin via Chrome+QR.

    Detached so it survives this (oneshot) process exiting — on systemd it's
    handed off via `systemd-run --user` so it isn't killed when this unit's
    cgroup is torn down at exit; elsewhere a plain detached Popen is enough.
    Guarded by auth.session's own lock file so a stuck relogin
    doesn't get relaunched on every subsequent 60s tick.

    Inside a PyInstaller-frozen build, sys.executable is the bundled binary
    itself (not a Python interpreter that can run a loose .py file) and
    AUTO_REFRESH_SCRIPT has no file on disk to point at — so instead we
    re-invoke the binary with a hidden flag that the app module dispatches straight
    to auto_refresh_session.main(), keeping it a separate detached process.

    force=True denotes a deliberate manual retry. It bypasses only persisted
    automatic-failure backoff (both the time-based cooldown and the
    consecutive-failure pause below); it never replaces an active QR-login
    process.

    Automatic Profil Zaufany attempts additionally stop being launched at
    all -- not just delayed -- once RetryBackoff.consecutive_failures()
    reaches MAX_CONSECUTIVE_AUTOMATIC_FAILURES, returning
    TRIGGER_MANUAL_REQUIRED instead. Unlike mObywatel's QR scan, a Profil
    Zaufany attempt submits a real password and, on a mismatched/expired SMS
    code, a real failed one-time-code attempt -- retrying those unattended
    forever (the plain time-based cooldown below caps out at once an hour,
    not never) risks tripping a temporary account lockout on the identity
    provider's own side. auth.session pushes a one-time notification the
    moment this threshold is first crossed; only a manual retry (this
    parameter's force=True) or a successful login clears it.
    A live lock always returns ``already_running`` so a second click cannot
    close a browser while the person is mid-scan. Dead or malformed lock files
    are still removed before launching a new process.

    notify_phone=False (the manual "Open browser"/login-screen buttons) skips
    the ntfy push telling the user to go scan a QR — they just clicked a
    button and are already sitting in front of Chrome watching it open, so a
    phone notification saying the same thing is just noise (and, worse, reads
    as an alert when nothing's actually wrong). The automatic auth_expired
    path keeps the push, since that's the one case where the user genuinely
    isn't watching and needs the nudge. The desktop notification still fires
    either way — it's local and harmless.

    Returns one of the TRIGGER_* outcome constants.
    """
    automatic = not force
    backoff = RetryBackoff(RELOGIN_BACKOFF_FILE)
    if not config.get("auto_refresh_chrome", True):
        return TRIGGER_DISABLED
    if (
        automatic
        and config.get("login_method") == "profil_zaufany"
        and backoff.consecutive_failures() >= MAX_CONSECUTIVE_AUTOMATIC_FAILURES
    ):
        logger.info(
            "outcome=auto_refresh_skipped detail=manual_required consecutive_failures=%d",
            backoff.consecutive_failures(),
        )
        return TRIGGER_MANUAL_REQUIRED
    remaining = backoff.cooldown_remaining(manual=force)
    if remaining:
        logger.info(
            "outcome=auto_refresh_skipped detail=backoff_active remaining_seconds=%d",
            remaining,
        )
        return TRIGGER_BACKOFF_ACTIVE
    if not chrome.chrome_available():
        logger.info("outcome=auto_refresh_no_browser detail=no_chromium_found")
        if automatic:
            backoff.record_failure("browser_unavailable")
        return TRIGGER_NO_BROWSER
    pid = _clear_stale_lock()
    if pid is not None:
        logger.info("outcome=auto_refresh_skipped detail=already_running pid=%s", pid)
        return TRIGGER_ALREADY_RUNNING
    if getattr(sys, "frozen", False):
        cmd = [sys.executable, "--internal-auto-refresh"]
    else:
        if not AUTO_REFRESH_SCRIPT.exists():
            return TRIGGER_LAUNCH_FAILED
        python = sys.executable
        # The Docker image contains systemd-run but no user service manager,
        # so `systemd-run --user` would fail there. The container's init and
        # entrypoint already keep a detached helper alive and clean it up.
        if shutil.which("systemd-run") and not SERVICE_MODE:
            cmd = [
                "systemd-run", "--user", "--collect",
                "--unit=info-kierowca-auto-refresh",
                "--description=info-kierowca.pl auto session refresh",
            ]
            # systemd-run starts a new user-service environment rather than
            # inheriting a caller's runtime overrides.  Keep the helper in
            # the same state home as this notifier: otherwise a preview or
            # alternate HOME writes its lock/session under the regular user
            # home while the app module polls the alternate location and concludes
            # that Chrome closed before a QR scan.
            for name in ("HOME", "XDG_CONFIG_HOME", "XDG_STATE_HOME"):
                if value := os.environ.get(name):
                    cmd.append(f"--setenv={name}={value}")
            cmd.extend([python, str(AUTO_REFRESH_SCRIPT)])
        else:
            cmd = [python, str(AUTO_REFRESH_SCRIPT)]
    if not notify_phone:
        cmd.append("--no-phone-push")
    if automatic:
        cmd.append("--automatic")
    # The child chooses the encoding of its own standard streams, including
    # in frozen builds. The redirected file handle carries no encoding.
    cmd.append("--utf8-output")
    try:
        # The helper needs the state directory for its lock, so a failure
        # here is a launch failure, not just a missing log.
        ensure_state_dir()
        with ExitStack() as stack:
            try:
                logf = stack.enter_context(open_log(AUTO_REFRESH_LOG_FILE))
                header = f"\n--- {datetime.now().isoformat()} launching: {cmd!r} ---\n"
                logf.write(header.encode("utf-8", "backslashreplace"))
            except OSError as e:
                logger.warning("outcome=auto_refresh_log_unavailable detail=%a", str(e))
                logf = None
            # Without a log, discard output rather than inherit this process's
            # handles: a caller capturing them would wait on the whole QR login.
            subprocess.Popen(
                cmd,
                stdout=logf if logf is not None else subprocess.DEVNULL,
                stderr=subprocess.STDOUT if logf is not None else subprocess.DEVNULL,
                start_new_session=True,
            )
        logger.info("outcome=auto_refresh_launched")
        return TRIGGER_MANUAL_RETRY_LAUNCHED if force else TRIGGER_LAUNCHED
    except Exception as e:
        logger.info("outcome=auto_refresh_launch_failed detail=%r", str(e))
        if automatic:
            backoff.record_failure("launch_failed")
        return TRIGGER_LAUNCH_FAILED


def restart_auto_refresh(
    logger, config, *, timeout=8, clock=time.monotonic, wall_clock=time.time,
    sleeper=time.sleep
):
    """Cooperatively replace a known active QR relogin helper.

    The active helper owns and terminates its Chrome child. This function only
    writes that helper's unguessable request token and waits for its lock to be
    released. It never signals a PID read from disk, and it never starts a
    replacement while the prior owner may still hold the profile/debug port.
    Older live PID-only locks therefore fail conservatively until that helper
    exits normally.
    """
    if not config.get("auto_refresh_chrome", True):
        return TRIGGER_DISABLED
    if not chrome.chrome_available():
        return TRIGGER_NO_BROWSER

    if not AUTO_REFRESH_LOCK.exists():
        outcome = trigger_auto_refresh(logger, config, force=True, notify_phone=False)
        return TRIGGER_RESTART_LAUNCHED if outcome == TRIGGER_MANUAL_RETRY_LAUNCHED else outcome

    owner = relogin_control.read_lock(AUTO_REFRESH_LOCK)
    if _clear_stale_lock() is None:
        outcome = trigger_auto_refresh(logger, config, force=True, notify_phone=False)
        return TRIGGER_RESTART_LAUNCHED if outcome == TRIGGER_MANUAL_RETRY_LAUNCHED else outcome
    if owner is None:
        logger.info("outcome=auto_refresh_restart_refused detail=unverifiable_legacy_lock")
        return TRIGGER_RESTART_UNAVAILABLE

    issued_at = wall_clock()
    relogin_control.write_restart_request(
        AUTO_REFRESH_RESTART_REQUEST, owner,
        issued_at=issued_at, expires_at=issued_at + timeout
    )
    deadline = clock() + timeout
    while clock() < deadline:
        lock_exists = AUTO_REFRESH_LOCK.exists()
        if lock_exists and relogin_control.read_lock(AUTO_REFRESH_LOCK) != owner:
            logger.info("outcome=auto_refresh_restart_failed detail=lock_owner_changed")
            relogin_control.clear_restart_request_if_owned(
                AUTO_REFRESH_RESTART_REQUEST, owner
            )
            return TRIGGER_SHUTDOWN_FAILED
        if not relogin_control.process_alive(owner.pid):
            if lock_exists:
                relogin_control.clear_if_owned(AUTO_REFRESH_LOCK, owner)
            break
        sleeper(min(0.1, max(0, deadline - clock())))
    if AUTO_REFRESH_LOCK.exists() or relogin_control.process_alive(owner.pid):
        logger.info("outcome=auto_refresh_restart_failed detail=shutdown_timeout")
        relogin_control.clear_restart_request_if_owned(
            AUTO_REFRESH_RESTART_REQUEST, owner
        )
        return TRIGGER_SHUTDOWN_FAILED

    relogin_control.clear_restart_request_if_owned(AUTO_REFRESH_RESTART_REQUEST, owner)
    outcome = trigger_auto_refresh(logger, config, force=True, notify_phone=False)
    if outcome == TRIGGER_MANUAL_RETRY_LAUNCHED:
        logger.info("outcome=auto_refresh_restart_launched")
        return TRIGGER_RESTART_LAUNCHED
    return outcome


def _clear_stale_lock():
    """Remove AUTO_REFRESH_LOCK unless a live helper holds it, and return
    that helper's pid (None when there is none now).

    Runs under the guard auth.session.acquire_lock() takes, so it never
    reads a lock that is still being written, and never deletes one a new
    helper published after this judged the old one dead.
    """
    if not AUTO_REFRESH_LOCK.exists():
        return None
    with fileio.exclusive(AUTO_REFRESH_LOCK):
        if not AUTO_REFRESH_LOCK.exists():
            return None
        pid = relogin_control.lock_pid(AUTO_REFRESH_LOCK)
        if pid is not None and relogin_control.process_alive(pid):
            return pid
        AUTO_REFRESH_LOCK.unlink(missing_ok=True)  # malformed or stale
        return None


def auto_refresh_in_progress():
    """Whether a launched auth.session helper is still alive and holding
    AUTO_REFRESH_LOCK — used by the app module's login screen to tell "still waiting
    on you to scan" apart from "Chrome was closed/crashed before you scanned,
    give up waiting and let the user retry" (see wait_for_cookies's docstring
    in auth.session: that process releases the lock and exits the
    moment its own Chrome disappears, whether from a scan, a close, or a
    crash — so the lock's liveness is exactly the signal we need here).
    """
    if not AUTO_REFRESH_LOCK.exists():
        return False
    pid = relogin_control.lock_pid(AUTO_REFRESH_LOCK)
    return pid is not None and relogin_control.process_alive(pid)

