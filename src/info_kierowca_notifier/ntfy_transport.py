"""Small, safe ntfy transport shared by every notification caller.

This module deliberately has no dependency on the application's higher-level
modules.  That keeps the browser helpers free of the notifier import cycle and
gives UI callers an honest, structured delivery result.
"""
from __future__ import annotations

from dataclasses import dataclass
from email.header import Header
import json
import ssl
import urllib.error
import urllib.request
from typing import Optional

from info_kierowca_notifier import telegram_transport, tls_transport


NTFY_URL = "https://ntfy.sh"
DEFAULT_TIMEOUT = 15

SUCCESS = "success"
HTTP_ERROR = "http_error"
NETWORK_ERROR = "network_error"
TLS_ERROR = "tls_error"
TLS_CONFIGURATION_ERROR = "tls_configuration_error"
NOT_CONFIGURED = "not_configured"


@dataclass(frozen=True)
class NotificationOutcome:
    """Safe result of a single ntfy request.

    ``detail`` is intentionally suitable for UI/logging: it never contains a
    topic, URL, headers, request body, or an exception string (which can embed
    a private ntfy topic in urllib errors).
    """

    kind: str
    detail: str
    http_status: Optional[int] = None

    @property
    def ok(self) -> bool:
        return self.kind == SUCCESS


def _tls_error(error: BaseException) -> bool:
    if isinstance(error, (ssl.SSLError, tls_transport.TLSConfigurationError)):
        return True
    if isinstance(error, urllib.error.URLError):
        return isinstance(error.reason, ssl.SSLError)
    return False


def header_value(text):
    """Return `text` in a form an HTTP header can carry.

    http.client encodes header values as Latin-1, so a title with an em dash
    or a Polish letter raised UnicodeEncodeError before anything was sent,
    and the failure was reported as a network error: the post-reservation
    "complete the payment" pushes never arrived. ntfy decodes RFC 2047
    encoded words; ASCII is sent unchanged.
    """
    if text.isascii():
        return text
    return Header(text, "utf-8").encode(linesep=" ")


def push_ntfy(
    topic, title, message, priority="default", tags=None, *,
    click=None, actions=None, attachment=None, filename=None, timeout=DEFAULT_TIMEOUT,
    copy_text=None, telegram_button=None,
):
    """Send one notification to Telegram (when configured) and to ntfy.

    Telegram goes first and needs no topic; see :mod:`telegram_transport`
    for why it exists. The result counts as delivered when either channel
    accepted it, so a caller that retries failed pushes does not repeat one
    that already reached the phone. ``copy_text`` is shown in Telegram as
    hidden tap-to-reveal text (the mObywatel login code) and
    ``telegram_button`` is a ``(label, https_url)`` button; ntfy ignores both.
    """
    telegram_detail = None
    telegram_ok = False
    if telegram_transport.configured():
        telegram_ok, telegram_detail = telegram_transport.send(
            title, message, priority=priority, click=click, attachment=attachment,
            copy_text=copy_text, button=telegram_button, timeout=timeout,
        )
    if not topic and telegram_detail is not None:
        return NotificationOutcome(SUCCESS if telegram_ok else NETWORK_ERROR, telegram_detail)
    outcome = _push_ntfy_only(
        topic, title, message, priority, tags, click=click, actions=actions,
        attachment=attachment, filename=filename, timeout=timeout,
    )
    if telegram_detail is None:
        return outcome
    detail = f"{telegram_detail} ntfy: {outcome.detail}"
    kind = SUCCESS if (telegram_ok or outcome.ok) else outcome.kind
    return NotificationOutcome(kind, detail, outcome.http_status)


def _push_ntfy_only(
    topic, title, message, priority="default", tags=None, *,
    click=None, actions=None, attachment=None, filename=None, timeout=DEFAULT_TIMEOUT,
):
    """Send one notification and return its verified delivery outcome.

    A successful outcome requires a 2xx HTTP response. TLS failures fail
    closed through :mod:`tls_transport`; this function never retries with a
    permissive context.

    ``click`` is the URL a tap on the notification opens (ntfy accepts app
    schemes such as ``mobywatel://`` too). ``actions`` is a list of ntfy
    action dicts, sent in ntfy's JSON header form so URLs containing commas
    or semicolons need no escaping. ``attachment`` (bytes) is uploaded as the
    request body with ``filename``; the text then travels in the ``Message``
    header, which is how ntfy pairs a file with a message.
    """
    if not topic:
        return NotificationOutcome(NOT_CONFIGURED, "No notification topic is configured.")

    headers = {"Title": header_value(title), "Priority": priority}
    if tags:
        headers["Tags"] = header_value(",".join(tags))
    if click:
        headers["Click"] = click
    if actions:
        headers["Actions"] = header_value(json.dumps(actions, separators=(",", ":")))
    if attachment is not None:
        headers["Filename"] = filename or "attachment"
        headers["Message"] = header_value(message.replace("\n", "\\n"))
        data, method = attachment, "PUT"
    else:
        data, method = message.encode("utf-8"), "POST"
    request = urllib.request.Request(
        f"{NTFY_URL}/{topic}", data=data, headers=headers, method=method
    )
    try:
        with tls_transport.urlopen(request, timeout=timeout) as response:
            status = getattr(response, "status", None)
            if status is None:
                status = response.getcode()
            if 200 <= status < 300:
                return NotificationOutcome(SUCCESS, "Notification accepted by ntfy.", status)
            return NotificationOutcome(HTTP_ERROR, f"ntfy returned HTTP {status}.", status)
    except urllib.error.HTTPError as error:
        return NotificationOutcome(HTTP_ERROR, f"ntfy returned HTTP {error.code}.", error.code)
    except Exception as error:
        if _tls_error(error):
            if isinstance(error, tls_transport.TLSConfigurationError):
                detail = "TLS trust configuration is invalid. Check the configured CA bundle."
                kind = TLS_CONFIGURATION_ERROR
            else:
                detail = "TLS certificate verification failed. Check your system trust settings."
                kind = TLS_ERROR
            return NotificationOutcome(kind, detail)
        return NotificationOutcome(NETWORK_ERROR, "Could not reach ntfy. Check your network connection.")
