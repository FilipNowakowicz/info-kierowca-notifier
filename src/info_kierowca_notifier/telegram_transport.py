"""Telegram delivery, sent alongside every ntfy push when configured.

Added 2026-12-10 by user request: the VPS the container runs on cannot open
HTTPS to ntfy.sh (the TLS handshake to that name stalls, while plain HTTP to
it and HTTPS to api.telegram.org both work), so mObywatel login codes and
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
import uuid

from info_kierowca_notifier import tls_transport


API_URL = "https://api.telegram.org"
TOKEN_ENV = "INFO_KIEROWCA_TELEGRAM_BOT_TOKEN"
CHAT_ID_ENV = "INFO_KIEROWCA_TELEGRAM_CHAT_ID"
DEFAULT_TIMEOUT = 15
# Telegram's limits: 4096 characters for a message, 1024 for a photo caption.
MAX_TEXT = 4000
MAX_CAPTION = 1000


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


def format_text(title, message, copy_text=None, limit=MAX_TEXT):
    """HTML message: bold title, body, and optional hidden copyable text.

    ``copy_text`` (the login code) sits under a spoiler: tapping reveals it,
    tapping the revealed code copies it.
    """
    parts = [f"<b>{html.escape(title)}</b>"]
    if message:
        parts.append(html.escape(message))
    if copy_text:
        parts.append(f"<tg-spoiler><code>{html.escape(copy_text)}</code></tg-spoiler>")
    text = "\n\n".join(parts)
    if len(text) <= limit:
        return text
    # Never cut inside a tag: drop the body rather than the copyable code.
    short = "\n\n".join(p for p in (parts[0], parts[-1] if copy_text else "") if p)
    return short if len(short) <= limit else html.escape(title)[:limit]


def _button(click, button=None):
    """Telegram buttons take only http(s) and tg:// links."""
    if button and isinstance(button[1], str) and button[1].startswith("https://"):
        return {"inline_keyboard": [[{"text": button[0], "url": button[1]}]]}
    if isinstance(click, str) and click.startswith(("https://", "http://")):
        return {"inline_keyboard": [[{"text": "Open", "url": click}]]}
    return None


def _multipart(fields, file_field, filename, content, content_type):
    boundary = uuid.uuid4().hex
    lines = []
    for name, value in fields.items():
        lines += [
            f"--{boundary}".encode(),
            f'Content-Disposition: form-data; name="{name}"'.encode(),
            b"",
            str(value).encode("utf-8"),
        ]
    lines += [
        f"--{boundary}".encode(),
        f'Content-Disposition: form-data; name="{file_field}"; filename="{filename}"'.encode(),
        f"Content-Type: {content_type}".encode(),
        b"",
        content,
        f"--{boundary}--".encode(),
        b"",
    ]
    return b"\r\n".join(lines), f"multipart/form-data; boundary={boundary}"


def send(title, message, *, priority="default", click=None, attachment=None,
         copy_text=None, button=None, timeout=DEFAULT_TIMEOUT, environ=None):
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
    if attachment is not None:
        fields["caption"] = format_text(title, message, copy_text, MAX_CAPTION)
        form = {k: (json.dumps(v) if isinstance(v, (dict, bool)) else v) for k, v in fields.items()}
        body, content_type = _multipart(form, "photo", "image.png", attachment, "image/png")
        method = "sendPhoto"
    else:
        fields["text"] = format_text(title, message, copy_text)
        fields["disable_web_page_preview"] = True
        body, content_type = json.dumps(fields).encode("utf-8"), "application/json"
        method = "sendMessage"
    request = urllib.request.Request(
        f"{API_URL}/bot{token}/{method}", data=body,
        headers={"Content-Type": content_type}, method="POST",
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
