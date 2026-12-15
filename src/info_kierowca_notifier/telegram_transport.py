"""Telegram delivery, sent alongside every ntfy push when configured.

Added 2026-12-10 by user request: the VPS the container runs on cannot open
HTTPS to ntfy.sh (the TLS handshake to that name stalls, while plain HTTP to
it and HTTPS to api.telegram.org both work), so mObywatel login reminders and
slot/reservation alerts never arrived.

Configured only through the environment, so the bot token never lands in
config.json or the Settings page:

- ``INFO_KIEROWCA_TELEGRAM_BOT_TOKEN``: the token @BotFather gives.
- ``INFO_KIEROWCA_TELEGRAM_CHAT_ID``: the chat to post to (your own user id
  for a private chat with the bot, after sending it /start).

The token is part of every request URL, so neither it nor any exception text
(urllib errors can embed the URL) ever goes into an outcome or a log line.
"""
from __future__ import annotations

import html
import json
import os
import urllib.error
import urllib.request

from info_kierowca_notifier import tls_transport


API_URL = "https://api.telegram.org"
TOKEN_ENV = "INFO_KIEROWCA_TELEGRAM_BOT_TOKEN"
CHAT_ID_ENV = "INFO_KIEROWCA_TELEGRAM_CHAT_ID"
DEFAULT_TIMEOUT = 15
# Telegram's limit is 4096 characters for a message.
MAX_TEXT = 4000


def credentials(environ=None):
    """(token, chat_id), or None when Telegram is not configured."""
    environ = os.environ if environ is None else environ
    token = (environ.get(TOKEN_ENV) or "").strip()
    chat_id = (environ.get(CHAT_ID_ENV) or "").strip()
    if not token or not chat_id:
        return None
    return token, chat_id


def configured(environ=None):
    return credentials(environ) is not None


def format_text(title, message, limit=MAX_TEXT):
    """HTML message: bold title, then the body."""
    parts = [f"<b>{html.escape(title)}</b>"]
    if message:
        parts.append(html.escape(message))
    text = "\n\n".join(parts)
    if len(text) <= limit:
        return text
    # Never cut inside a tag: drop the body rather than the title.
    return parts[0] if len(parts[0]) <= limit else html.escape(title)[:limit]


def _button(click, button=None):
    """Telegram buttons take only http(s) and tg:// links."""
    if button and isinstance(button[1], str) and button[1].startswith("https://"):
        return {"inline_keyboard": [[{"text": button[0], "url": button[1]}]]}
    if isinstance(click, str) and click.startswith(("https://", "http://")):
        return {"inline_keyboard": [[{"text": "Open", "url": click}]]}
    return None


def send(title, message, *, priority="default", click=None, button=None,
         timeout=DEFAULT_TIMEOUT, environ=None):
    """Send one Telegram message. Returns (ok, detail); detail is log-safe."""
    creds = credentials(environ)
    if creds is None:
        return False, "Telegram is not configured."
    token, chat_id = creds
    fields = {"chat_id": chat_id, "parse_mode": "HTML"}
    if priority in ("min", "low"):
        fields["disable_notification"] = True
    markup = _button(click, button)
    if markup:
        fields["reply_markup"] = markup
    fields["text"] = format_text(title, message)
    fields["disable_web_page_preview"] = True
    request = urllib.request.Request(
        f"{API_URL}/bot{token}/sendMessage", data=json.dumps(fields).encode("utf-8"),
        headers={"Content-Type": "application/json"}, method="POST",
    )
    try:
        with tls_transport.urlopen(request, timeout=timeout) as response:
            status = getattr(response, "status", None) or response.getcode()
            if 200 <= status < 300:
                return True, "Telegram: sent."
            return False, f"Telegram returned HTTP {status}."
    except urllib.error.HTTPError as error:
        return False, f"Telegram returned HTTP {error.code}."
    except Exception:
        return False, "Could not reach Telegram."
