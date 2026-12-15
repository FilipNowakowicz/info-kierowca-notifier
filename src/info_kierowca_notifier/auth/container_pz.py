"""Profil Zaufany in the Docker container, which has no OS credential vault.

Added 2026-12-14 by user request, so the container can renew its session
around the clock without a QR scan. The desktop app keeps the password in the
OS keyring (``auth.credentials``); the container has none, so it reads it from
a file mounted as a Docker secret instead:

- ``INFO_KIEROWCA_PZ_USERNAME``: the Profil Zaufany login.
- ``INFO_KIEROWCA_PZ_PASSWORD_FILE``: path of a file holding only the
  password (``/run/secrets/pz_password``, see docs/DOCKER.md). It is read at
  each login and never copied into config.json, a log or a response.

The SMS code arrives through ``auth.sms_webhook``. Container Profil Zaufany is
on only when both the credentials and the webhook token are configured;
otherwise the container stays mObywatel-only, as before.
"""
import os
from pathlib import Path

from info_kierowca_notifier.auth import sms_webhook
from info_kierowca_notifier.auth.credentials import CredentialNotFound

USERNAME_ENV = "INFO_KIEROWCA_PZ_USERNAME"
PASSWORD_FILE_ENV = "INFO_KIEROWCA_PZ_PASSWORD_FILE"
# A password file is a few dozen bytes; refuse to read anything big.
MAX_PASSWORD_FILE_BYTES = 1024


def _settings(environ=None):
    environ = os.environ if environ is None else environ
    username = (environ.get(USERNAME_ENV) or "").strip()
    password_file = (environ.get(PASSWORD_FILE_ENV) or "").strip()
    return username, password_file


def username(environ=None):
    return _settings(environ)[0]


def credentials_configured(environ=None):
    name, password_file = _settings(environ)
    return bool(name and password_file)


def enabled(environ=None):
    """Whether the container should log in with Profil Zaufany."""
    return credentials_configured(environ) and sms_webhook.configured(environ)


def load_credentials(environ=None):
    """(username, password) from the environment and the secret file.

    Raises CredentialNotFound when either is missing or unreadable, which the
    relogin helper already reports as "secure credentials are unavailable".
    """
    name, password_file = _settings(environ)
    if not name or not password_file:
        raise CredentialNotFound("No Profil Zaufany secret is configured.")
    try:
        path = Path(password_file)
        if path.stat().st_size > MAX_PASSWORD_FILE_BYTES:
            raise CredentialNotFound("The Profil Zaufany password file is too large.")
        password = path.read_text(encoding="utf-8").strip("\r\n")
    except OSError as exc:
        raise CredentialNotFound("The Profil Zaufany password file can't be read.") from exc
    if not password:
        raise CredentialNotFound("The Profil Zaufany password file is empty.")
    return name, password
