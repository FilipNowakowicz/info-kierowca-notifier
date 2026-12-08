"""File operations that must behave the same on Windows as on POSIX.

Imports nothing from the project, like paths.py, so any module can use it.
"""
import contextlib
import os
import tempfile
import time

if os.name == "nt":
    import msvcrt
else:
    import fcntl

REPLACE_ATTEMPTS = 20
REPLACE_RETRY_SECONDS = 0.01
GUARD_TIMEOUT_SECONDS = 10.0
GUARD_RETRY_SECONDS = 0.01


def _retry_sharing_violation(operation, attempts, sleeper):
    for attempt in range(attempts):
        try:
            return operation()
        except PermissionError:
            if os.name != "nt" or attempt == attempts - 1:
                raise
            sleeper(REPLACE_RETRY_SECONDS * (attempt + 1))


def replace(source, destination, attempts=REPLACE_ATTEMPTS, sleeper=time.sleep):
    """os.replace(), retried briefly where Windows refuses it.

    Windows denies the rename while another writer is replacing the same file
    or a reader has it open (Python's open() does not share delete access).
    Here that is the dashboard reading status.json every few seconds while the
    poll loop rewrites it, or the app reading config.json/session.json while a
    helper process writes them. Both last milliseconds, so a short retry is
    enough. POSIX renames never fail this way and are not retried.
    """
    _retry_sharing_violation(lambda: os.replace(source, destination), attempts, sleeper)


def unlink(path, attempts=REPLACE_ATTEMPTS, sleeper=time.sleep):
    """Path.unlink(missing_ok=True), with the same Windows retry as replace()."""
    _retry_sharing_violation(lambda: path.unlink(missing_ok=True), attempts, sleeper)


def make_private_dir(path):
    """Create `path` (and parents) owner-only, tightening it if it already exists.

    mkdir's ``mode`` is ignored when the directory exists, hence the chmod —
    but only on POSIX. On Windows chmod cannot restrict access at all (it only
    toggles the read-only attribute) and it needs FILE_WRITE_ATTRIBUTES on the
    directory, which the user lacks when it was created elevated or is owned
    by another account: there it raised PermissionError (WinError 5) and the
    app crashed on startup.
    """
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    if os.name == "posix":
        path.chmod(0o700)
    return path


def write_private_text(path, text):
    """Atomically publish `text` at `path`, owner-only from the first byte.

    The temporary file gets a unique name (mkstemp, created 0600), so two
    writers of the same file, e.g. the cookie-pull tool and the relogin helper
    both saving session.json, can never share or truncate each other's staging
    file. A fixed "<name>.tmp" let one writer publish the other's data while
    the other failed its rename.
    """
    descriptor, name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    temporary = path.with_name(os.path.basename(name))
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        replace(temporary, path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def guard_path(path):
    """The companion file exclusive() locks for `path`. Never replaced or
    deleted, so its lock is not lost when `path` itself is."""
    return path.with_name(f".{path.name}.guard")


def _try_lock(descriptor):
    try:
        if os.name == "nt":
            os.lseek(descriptor, 0, os.SEEK_SET)
            msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
        else:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


def _unlock(descriptor):
    if os.name == "nt":
        os.lseek(descriptor, 0, os.SEEK_SET)
        msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)
    else:
        fcntl.flock(descriptor, fcntl.LOCK_UN)


@contextlib.contextmanager
def exclusive(path, timeout=GUARD_TIMEOUT_SECONDS, clock=time.monotonic, sleeper=time.sleep):
    """Hold an inter-process lock on `path` for the length of the block.

    For check-then-act steps on a state file that several processes touch:
    taking the relogin lock (look for a live owner, clear a stale one, publish
    our own) and writing back session.json only if nobody replaced it. Every
    participant must take the same guard; holders keep it for milliseconds.
    The OS drops the lock if its holder dies, so a crash cannot wedge it.
    Raises TimeoutError (an OSError) if it cannot be had within `timeout`.
    """
    guard = guard_path(path)
    guard.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor = os.open(guard, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        deadline = clock() + timeout
        while not _try_lock(descriptor):
            if clock() >= deadline:
                raise TimeoutError(f"timed out waiting for {guard}")
            sleeper(GUARD_RETRY_SECONDS)
        try:
            yield
        finally:
            _unlock(descriptor)
    finally:
        os.close(descriptor)
