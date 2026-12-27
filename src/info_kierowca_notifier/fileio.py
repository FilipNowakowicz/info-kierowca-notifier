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

    mkdir's ``mode`` is ignored when the directory exists, hence the chmod.

    Windows gets neither, and relies on the ACL inherited from the user's
    profile. chmod there only toggles the read-only attribute, and raises
    PermissionError (WinError 5) without FILE_WRITE_ATTRIBUTES, which crashed
    the app on startup. mode=0o700 is worse: since CPython 3.11.10/3.12.4 it
    sets an ACL of SYSTEM, Administrators and the owner only, so a directory
    first created "as administrator" can be closed to the same user's normal
    runs.
    """
    if os.name == "posix":
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
        path.chmod(0o700)
    else:
        path.mkdir(parents=True, exist_ok=True)
    return path


def check_private_dir(path, files=()):
    """Create `path` if needed and raise OSError unless it is really usable:
    a file can be created and deleted in it, and each of `files` that exists
    can be read.

    Tried rather than asked: os.access() ignores Windows ACLs. Not mkstemp()
    either, which on Windows takes a denied directory for a name collision
    and retries practically forever.
    """
    make_private_dir(path)
    probe = path / f".write-test.{os.getpid()}"
    os.close(os.open(probe, os.O_WRONLY | os.O_CREAT, 0o600))
    unlink(probe)
    for file in files:
        try:
            _retry_sharing_violation(
                lambda: os.close(os.open(file, os.O_RDONLY)), REPLACE_ATTEMPTS, time.sleep
            )
        except FileNotFoundError:
            pass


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


def sync_directory(path):
    """Make renames in `path` survive a power cut, where the system can do that."""
    if os.name != "posix":
        return
    with contextlib.suppress(OSError):  # not every file system syncs a directory
        descriptor = os.open(path, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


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


def hold(path, attempts=50, sleeper=time.sleep):
    """Lock `path` until release_hold() or the end of this process, and return
    the descriptor, or None if it can't be had. is_held() then tells whether
    that process still exists, which a PID alone can't: after a crash or a
    reboot the number may belong to something else."""
    try:
        descriptor = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    except OSError:
        return None
    for _ in range(attempts):  # is_held() takes the lock for a moment
        if _try_lock(descriptor):
            return descriptor
        sleeper(GUARD_RETRY_SECONDS)
    os.close(descriptor)
    return None


def release_hold(descriptor):
    try:
        _unlock(descriptor)
    finally:
        os.close(descriptor)


def is_held(path):
    """Whether a process has hold() on `path`. True when that can't be told."""
    try:
        descriptor = os.open(path, os.O_RDWR)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    try:
        if not _try_lock(descriptor):
            return True
        _unlock(descriptor)
        return False
    finally:
        os.close(descriptor)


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
    make_private_dir(guard.parent)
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
