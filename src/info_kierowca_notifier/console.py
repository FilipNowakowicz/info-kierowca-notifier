"""Standard-stream setup shared by the detached browser helpers."""
import sys


def configure_output(*, utf8):
    """Make print() unable to crash on text the stream's code page lacks.

    The auth and booking helpers run detached with stdout/stderr redirected
    to a log file. A redirected stream defaults to the locale code page, so on
    a Windows machine using e.g. CP1251 a Polish label such as "Zaloguj się"
    or "WORD Białystok" raised UnicodeEncodeError and killed the helper
    (#109, #111). With utf8=True (the launchers pass --utf8-output) the log is
    written as UTF-8; backslashreplace covers any stream we do not own.
    Line buffering makes the log readable while the helper is still running.
    """
    options = {"line_buffering": True, "errors": "backslashreplace"}
    if utf8:
        options["encoding"] = "utf-8"
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(**options)
        except (AttributeError, OSError, ValueError):
            pass  # A windowed executable may have no streams at all.
