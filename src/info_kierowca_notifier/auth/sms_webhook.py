"""Profil Zaufany SMS codes forwarded by the phone, for phones without
Google Messages Web (an iPhone).

Added 2026-12-14 by user request: the automatic Profil Zaufany login reads its
one-time SMS code from a paired Google Messages Web tab, which only works with
an Android phone. On an iPhone, a Shortcuts automation ("When I get a message
containing ...") posts the SMS text to the dashboard's
``POST /pz-sms/<token>`` instead (the token can also go in an
``Authorization: Bearer`` header). The dashboard keeps only the 8-digit code and the SMS's own
timestamp in ``paths.PZ_SMS_CODE_FILE`` (0600), and the relogin helper reads
that file through :class:`WebhookSMSProvider`, which answers the same
``get_latest_pz_code()`` call as ``auth.sms.GoogleMessagesWebProvider``.

Configured only through the environment:
``INFO_KIEROWCA_SMS_WEBHOOK_TOKEN`` is the shared secret the phone sends in
the link or as a Bearer header. Without it the endpoint does not exist.

Only text in the PZePUAP format (``dd.mm.yyyy godz. hh:mm:ss ... Kod:
12345678``, the same pattern the Google Messages reader matches) is accepted,
so a bank code that happens to pass the phone's filter is never stored. The
SMS text itself is never written or logged.
"""
import hmac
import json
import os
import re
import time

from info_kierowca_notifier import fileio
from info_kierowca_notifier.auth.sms import OTP_RE, SMSResult, warsaw_timestamp
from info_kierowca_notifier.paths import PZ_SMS_CODE_FILE, PZ_SMS_LAST_FILE

TOKEN_ENV = "INFO_KIEROWCA_SMS_WEBHOOK_TOKEN"
# Long enough that guessing it over the network is hopeless.
MIN_TOKEN_LENGTH = 24
# The SMS text is short; anything much longer is not one.
MAX_BODY_BYTES = 4096
# Same freshness rules as the Google Messages reader.
MAX_CODE_AGE_SECONDS = 300
MAX_FUTURE_SKEW_SECONDS = 30

PZ_SMS_RE = re.compile(
    r"(\d{2})\.(\d{2})\.(\d{4}),?\s*godz\.\s*(\d{2}):(\d{2}):(\d{2}).*?Kod:\s*(\d{8})\b",
    re.IGNORECASE | re.DOTALL,
)

STORED = "stored"
NOT_A_PZ_SMS = "not_a_pz_sms"


def token(environ=None):
    environ = os.environ if environ is None else environ
    value = (environ.get(TOKEN_ENV) or "").strip()
    return value if len(value) >= MIN_TOKEN_LENGTH else None


def configured(environ=None):
    return token(environ) is not None


def authorized(header_value, environ=None):
    """Whether an ``Authorization`` header carries the configured token."""
    expected = token(environ)
    if expected is None or not header_value:
        return False
    scheme, _, supplied = header_value.strip().partition(" ")
    if scheme.lower() != "bearer":
        return False
    return hmac.compare_digest(supplied.strip().encode("utf-8"), expected.encode("utf-8"))


WEBHOOK_PATH = "/pz-sms"


def is_webhook_path(path):
    path = (path or "").split("?", 1)[0]
    return path == WEBHOOK_PATH or path.startswith(WEBHOOK_PATH + "/")


def path_token(path):
    """The token in ``/pz-sms/<token>``, or None."""
    path = (path or "").split("?", 1)[0]
    prefix = WEBHOOK_PATH + "/"
    if not path.startswith(prefix):
        return None
    return path[len(prefix):].strip("/") or None


def authorized_request(path, header_value, environ=None):
    """Token in the path (one link for Shortcuts) or a Bearer header."""
    supplied = path_token(path)
    if supplied is not None:
        expected = token(environ)
        return expected is not None and hmac.compare_digest(
            supplied.encode("utf-8"), expected.encode("utf-8"))
    return authorized(header_value, environ)


def text_from_body(raw, content_type=None):
    """The SMS text from a request body: JSON {"text": ...} or plain text."""
    try:
        body = raw.decode("utf-8")
    except (AttributeError, UnicodeDecodeError):
        return None
    stripped = body.strip()
    if stripped.startswith("{"):
        try:
            payload = json.loads(stripped)
        except ValueError:
            payload = None
        if isinstance(payload, dict):
            value = payload.get("text")
            return value if isinstance(value, str) else None
    return body


def parse_pz_sms(text, near=None):
    """(code, sms_timestamp) from a PZePUAP SMS, or None.

    The timestamp is the one printed in the SMS (Warsaw time), so freshness
    is judged the same way as for the Google Messages reader. ``near`` is the
    time it arrived, see warsaw_timestamp().
    """
    if not isinstance(text, str):
        return None
    match = PZ_SMS_RE.search(text)
    if not match:
        return None
    day, month, year, hour, minute, second = map(int, match.groups()[:6])
    try:
        stamp = warsaw_timestamp(year, month, day, hour, minute, second, near=near)
    except (OverflowError, ValueError):
        return None
    return match.group(7), stamp


def record_sms(text, path=None, now=time.time, last_path=None):
    """Store the code from a forwarded SMS. Returns STORED or NOT_A_PZ_SMS."""
    path = PZ_SMS_CODE_FILE if path is None else path
    received_at = now()
    parsed = parse_pz_sms(text, near=received_at)
    if parsed is None:
        return NOT_A_PZ_SMS
    code, stamp = parsed
    fileio.make_private_dir(path.parent)
    fileio.write_private_text(path, json.dumps(
        {"code": code, "sms_timestamp": stamp, "received_at": received_at}
    ))
    try:
        last_path = PZ_SMS_LAST_FILE if last_path is None else last_path
        fileio.write_private_text(last_path, json.dumps({"received_at": received_at}))
    except OSError:
        pass  # only shown on the dashboard; the code itself is stored
    return STORED


def last_received_at(path=None):
    """Epoch seconds of the last forwarded Profil Zaufany SMS, or None."""
    try:
        value = json.loads((PZ_SMS_LAST_FILE if path is None else path).read_text(encoding="utf-8"))
        stamp = value.get("received_at") if isinstance(value, dict) else None
    except (OSError, ValueError):
        return None
    if isinstance(stamp, bool) or not isinstance(stamp, (int, float)):
        return None
    return float(stamp)


def forget(path=None):
    try:
        fileio.unlink(PZ_SMS_CODE_FILE if path is None else path)
    except OSError:
        pass


class WebhookSMSProvider:
    """Reads the forwarded code; same contract as GoogleMessagesWebProvider."""

    def __init__(self, path=None, wall_clock=None):
        self.path = PZ_SMS_CODE_FILE if path is None else path
        self.wall_clock = wall_clock or time.time

    def get_latest_pz_code(self, after_timestamp, used_codes=None,
                           tolerance_seconds=30):
        used_codes = used_codes or set()
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            code = data["code"]
            stamp = float(data["sms_timestamp"])
        except FileNotFoundError:
            return SMSResult("no_current_otp")
        except (OSError, ValueError, KeyError, TypeError):
            return SMSResult("no_current_otp")
        if not isinstance(code, str) or not OTP_RE.fullmatch(code) or code in used_codes:
            return SMSResult("no_current_otp")
        now = self.wall_clock()
        if (stamp < after_timestamp - tolerance_seconds or
                now - stamp > MAX_CODE_AGE_SECONDS or
                stamp > now + MAX_FUTURE_SKEW_SECONDS):
            return SMSResult("stale_otp")
        return SMSResult("found", code=code, timestamp=stamp)
