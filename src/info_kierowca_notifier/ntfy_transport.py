"""Small, safe ntfy transport shared by every notification caller.

This module deliberately has no dependency on the application's higher-level
modules.  That keeps the browser helpers free of the notifier import cycle and
gives UI callers an honest, structured delivery result.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import timezone
from email.utils import parsedate_to_datetime
import math
import socket
import ssl
import time
import urllib.error
import urllib.request
from typing import Optional

from info_kierowca_notifier import tls_transport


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
    retry_at: Optional[float] = None
    request_not_sent: bool = False

    @property
    def ok(self) -> bool:
        return self.kind == SUCCESS

    @property
    def retryable(self) -> bool:
        return self.request_not_sent or self.http_status in (429, 503)

    @property
    def delivery_unknown(self) -> bool:
        # A gateway error can occur after the publisher has accepted the POST.
        return self.http_status in (502, 504) or (
            self.kind == NETWORK_ERROR and not self.request_not_sent
        )


def _retry_at(headers) -> Optional[float]:
    raw = headers.get("Retry-After") if headers is not None else None
    if not raw:
        return None
    raw = raw.strip()
    if raw.isascii() and raw.isdecimal():
        deadline = time.time() + float(raw)
        return deadline if math.isfinite(deadline) else None
    try:
        date = parsedate_to_datetime(raw)
        if date.tzinfo is None:
            date = date.replace(tzinfo=timezone.utc)
        return date.timestamp()
    except (ValueError, OverflowError, OSError):
        return None


def _http_failure(status, headers):
    return NotificationOutcome(
        HTTP_ERROR, f"ntfy returned HTTP {status}.", status, retry_at=_retry_at(headers)
    )


def _tls_error(error: BaseException) -> bool:
    if isinstance(error, (ssl.SSLError, tls_transport.TLSConfigurationError)):
        return True
    if isinstance(error, urllib.error.URLError):
        return isinstance(error.reason, ssl.SSLError)
    return False


def push_ntfy(topic, title, message, priority="default", tags=None, *,
              timeout=DEFAULT_TIMEOUT, track_delivery=False):
    """Send one notification and return its verified delivery outcome.

    A successful outcome requires a 2xx HTTP response. TLS failures fail
    closed through :mod:`tls_transport`; this function never retries with a
    permissive context.
    """
    if not topic:
        return NotificationOutcome(NOT_CONFIGURED, "No notification topic is configured.")

    headers = {"Title": title, "Priority": priority}
    if tags:
        headers["Tags"] = ",".join(tags)
    request = urllib.request.Request(
        f"{NTFY_URL}/{topic}", data=message.encode("utf-8"), headers=headers, method="POST"
    )
    preparing = track_delivery
    try:
        if track_delivery:
            # A redirected GET can hide the POST's outcome. Keep the original
            # response and distinguish preparation from sending the request.
            opener = tls_transport.prepare_opener(request, timeout=timeout, follow_redirects=False)
            preparing = False
            exchange = opener.open(request, timeout=timeout)
        else:
            exchange = tls_transport.urlopen(request, timeout=timeout)
        with exchange as response:
            status = getattr(response, "status", None)
            if status is None:
                status = response.getcode()
            if 200 <= status < 300:
                return NotificationOutcome(SUCCESS, "Notification accepted by ntfy.", status)
            return _http_failure(status, getattr(response, "headers", None))
    except urllib.error.HTTPError as error:
        with error:
            return _http_failure(error.code, error.headers)
    except Exception as error:
        if _tls_error(error):
            if isinstance(error, tls_transport.TLSConfigurationError):
                detail = "TLS trust configuration is invalid. Check the configured CA bundle."
                kind = TLS_CONFIGURATION_ERROR
            else:
                detail = "TLS certificate verification failed. Check your system trust settings."
                kind = TLS_ERROR
            return NotificationOutcome(kind, detail)
        reason = error.reason if isinstance(error, urllib.error.URLError) else error
        return NotificationOutcome(
            NETWORK_ERROR,
            "Could not reach ntfy. Check your network connection.",
            request_not_sent=track_delivery and (
                isinstance(reason, (socket.gaierror, ConnectionRefusedError))
                or (preparing and isinstance(reason, OSError))
            ),
        )
