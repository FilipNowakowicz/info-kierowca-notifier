"""Best-effort diagnostics for the authentication helper."""
import os
import sys

from info_kierowca_notifier.paths import AUTO_REFRESH_LOG_FILE, ensure_state_dir


def open_log(path):
    # Apply owner-only permissions to both new and existing log files.
    def open_private(path, flags):
        fd = os.open(path, flags, 0o600)
        try:
            os.chmod(path, 0o600)
        except OSError:
            os.close(fd)
            raise
        return fd

    return open(path, "ab", buffering=0, opener=open_private)


def configure_output(*, utf8):
    options = {"line_buffering": True, "errors": "backslashreplace"}
    if utf8:
        options["encoding"] = "utf-8"
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(**options)
        except (AttributeError, OSError, ValueError):
            pass  # A windowed executable may have no streams at all.


def log(message):
    line = message + "\n"
    for stream in (sys.stdout, sys.stderr):
        if stream is None:
            continue
        try:
            encoding = getattr(stream, "encoding", None)
            output = line.encode(encoding, "backslashreplace").decode(encoding) if encoding else line
            stream.write(output)
            stream.flush()
        except (AttributeError, LookupError, OSError, ValueError):
            continue
        return

    try:
        ensure_state_dir()
        with open_log(AUTO_REFRESH_LOG_FILE) as log_file:
            log_file.write(line.encode("utf-8", "backslashreplace"))
    except OSError:
        pass  # Both streams and the fallback file are unavailable.
