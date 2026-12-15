"""Wake-up alarm for a new reservation, through Pushover's emergency priority.

Added 2026-12-14 by user request: the container books around the clock, and
a reservation made at night has to be paid within minutes, but an ntfy push
cannot ring a phone that is on silent or in Sleep focus.
Pushover's emergency priority (2) can: with Critical Alerts allowed for the
Pushover app it sounds through silent mode and Focus, and it repeats every
``RETRY_SECONDS`` until the alarm is acknowledged in the app or
``EXPIRE_SECONDS`` pass.

Only the "reservation created, pay now" push rings (``push_ntfy(...,
alarm=True)``): a found slot or a failed attempt is not worth waking up for.

Configured only through the environment:

- ``INFO_KIEROWCA_PUSHOVER_TOKEN``: the application API token from
  pushover.net ("Create an Application").
- ``INFO_KIEROWCA_PUSHOVER_USER``: your user key from the pushover.net
  dashboard.

Both are sent only to api.pushover.net. Neither they nor exception text
(which could carry the request) ever reaches an outcome or a log line.
"""
from __future__ import annotations

import os
import urllib.error
import urllib.parse
import urllib.request

from info_kierowca_notifier import tls_transport

API_URL = "https://api.pushover.net/1/messages.json"
TOKEN_ENV = "INFO_KIEROWCA_PUSHOVER_TOKEN"
USER_ENV = "INFO_KIEROWCA_PUSHOVER_USER"
DEFAULT_TIMEOUT = 15
EMERGENCY_PRIORITY = 2
# Pushover's minimum retry, by user request (2026-12-15): once a minute
# was not enough to wake them. An hour covers any payment window.
RETRY_SECONDS = 30
EXPIRE_SECONDS = 3600
# Settings' "Send test alarm": long enough to hear the repeat, short enough
# not to ring for an hour if it is ignored.
TEST_EXPIRE_SECONDS = 300
SOUND = "persistent"
# Pushover's limits: 250 characters for a title, 1024 for a message, 512 for a URL.
MAX_TITLE = 250
MAX_MESSAGE = 1024
MAX_URL = 512


def credentials(environ=None):
    """(token, user), or None when the alarm is not configured."""
    environ = os.environ if environ is None else environ
    token = (environ.get(TOKEN_ENV) or "").strip()
    user = (environ.get(USER_ENV) or "").strip()
    if not token or not user:
        return None
    return token, user


def configured(environ=None):
    return credentials(environ) is not None


def build_fields(title, message, *, click=None, token, user, expire=EXPIRE_SECONDS):
    fields = {
        "token": token,
        "user": user,
        "title": (title or "info-kierowca")[:MAX_TITLE],
        "message": (message or title or "info-kierowca")[:MAX_MESSAGE],
        "priority": str(EMERGENCY_PRIORITY),
        "retry": str(RETRY_SECONDS),
        "expire": str(expire),
        "sound": SOUND,
    }
    if isinstance(click, str) and click.startswith("https://") and len(click) <= MAX_URL:
        fields["url"] = click
    return fields


def send(title, message, *, click=None, timeout=DEFAULT_TIMEOUT, environ=None,
         expire=EXPIRE_SECONDS):
    """Raise one emergency alarm. Returns (ok, detail); detail is log-safe."""
    creds = credentials(environ)
    if creds is None:
        return False, "Pushover is not configured."
    token, user = creds
    body = urllib.parse.urlencode(
        build_fields(title, message, click=click, token=token, user=user, expire=expire)
    ).encode("utf-8")
    request = urllib.request.Request(
        API_URL, data=body,
        headers={"Content-Type": "application/x-www-form-urlencoded"}, method="POST",
    )
    try:
        with tls_transport.urlopen(request, timeout=timeout) as response:
            status = getattr(response, "status", None) or response.getcode()
            if 200 <= status < 300:
                return True, "Pushover alarm: sent."
            return False, f"Pushover returned HTTP {status}."
    except urllib.error.HTTPError as error:
        return False, f"Pushover returned HTTP {error.code}."
    except Exception:
        return False, "Could not reach Pushover."
