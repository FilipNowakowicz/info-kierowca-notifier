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

from info_kierowca_notifier import alarm_transport, telegram_transport, tls_transport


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
    click=None, actions=None, alarm=False, timeout=DEFAULT_TIMEOUT, telegram_button=None,
):
    """Send one notification to Telegram and Pushover (when configured) and to ntfy.

    Telegram goes first and needs no topic; see :mod:`telegram_transport`
    for why it exists. ``alarm=True`` also rings the Pushover wake-up alarm
    when it is configured (see :mod:`alarm_transport`); only the
    "reservation created, pay now" push sets it. The result counts as
    delivered when any channel accepted it, so a caller that retries failed
    pushes does not repeat one that already reached the phone.
    ``telegram_button`` is a ``(label, https_url)`` button; ntfy ignores it.
    """
    extra = []  # (ok, log-safe detail) from the optional channels
    if telegram_transport.configured():
        extra.append(telegram_transport.send(
            title, message, priority=priority, click=click,
            button=telegram_button, timeout=timeout,
        ))
    if alarm and alarm_transport.configured():
        extra.append(alarm_transport.send(title, message, click=click, timeout=timeout))
    extra_ok = any(ok for ok, _ in extra)
    extra_detail = " ".join(detail for _, detail in extra)
    if not topic and extra:
        return NotificationOutcome(SUCCESS if extra_ok else NETWORK_ERROR, extra_detail)
    outcome = _push_ntfy_only(
        topic, title, message, priority, tags, click=click, actions=actions, timeout=timeout,
    )
    if not extra:
        return outcome
    kind = SUCCESS if (extra_ok or outcome.ok) else outcome.kind
    return NotificationOutcome(kind, f"{extra_detail} ntfy: {outcome.detail}", outcome.http_status)


def _push_ntfy_only(
    topic, title, message, priority="default", tags=None, *,
    click=None, actions=None, timeout=DEFAULT_TIMEOUT,
):
    """Send one notification and return its verified delivery outcome.

    A successful outcome requires a 2xx HTTP response. TLS failures fail
    closed through :mod:`tls_transport`; this function never retries with a
    permissive context.

    ``click`` is the URL a tap on the notification opens. ``actions`` is a
    list of ntfy action dicts, sent in ntfy's JSON header form so URLs
    containing commas or semicolons need no escaping.
    """
    if not (alarm and alarm_transport.configured()):
        return _push_ntfy_only(topic, title, message, priority, tags, click=click, timeout=timeout)
    alarm_ok, alarm_detail = alarm_transport.send(title, message, click=click, timeout=timeout)
    if not topic:
        return NotificationOutcome(SUCCESS if alarm_ok else NETWORK_ERROR, alarm_detail)
    outcome = _push_ntfy_only(topic, title, message, priority, tags, click=click, timeout=timeout)
    kind = SUCCESS if (alarm_ok or outcome.ok) else outcome.kind
    return NotificationOutcome(kind, f"{alarm_detail} ntfy: {outcome.detail}", outcome.http_status)


def _push_ntfy_only(topic, title, message, priority, tags, *, click=None, timeout=DEFAULT_TIMEOUT):
    if not topic:
        return NotificationOutcome(NOT_CONFIGURED, "No notification topic is configured.")

    headers = {"Title": header_value(title), "Priority": priority}
    if tags:
        headers["Tags"] = header_value(",".join(tags))
    if click:
        headers["Click"] = click
    if actions:
        headers["Actions"] = header_value(json.dumps(actions, separators=(",", ":")))
    request = urllib.request.Request(
        f"{NTFY_URL}/{topic}", data=message.encode("utf-8"), headers=headers, method="POST"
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
