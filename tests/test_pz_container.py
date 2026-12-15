"""Unattended Profil Zaufany in the container: the phone's SMS webhook and
the Docker-secret password (2026-12-14)."""
import io
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

from info_kierowca_notifier import app
from info_kierowca_notifier.auth import container_pz, session, sms_webhook
from info_kierowca_notifier.auth.credentials import CredentialNotFound
from info_kierowca_notifier.auth.sms import WARSAW_TIMEZONE

sys.path.insert(0, str(Path(__file__).parent))
from test_local_http_guard import GOOD_HOST, make_handler  # noqa: E402

TOKEN = "t" * 32
WEBHOOK_ENV = {sms_webhook.TOKEN_ENV: TOKEN}


def pz_sms(when, code="12345678"):
    stamp = when.strftime("%d.%m.%Y godz. %H:%M:%S")
    return f"Operacja z dnia {stamp}. Kod: {code} Profil Zaufany"


def warsaw(*args):
    return datetime(*args, tzinfo=WARSAW_TIMEZONE)


class WebhookTokenTests(unittest.TestCase):
    def test_short_or_missing_token_means_not_configured(self):
        self.assertFalse(sms_webhook.configured({}))
        self.assertFalse(sms_webhook.configured({sms_webhook.TOKEN_ENV: "short"}))
        self.assertTrue(sms_webhook.configured(WEBHOOK_ENV))

    def test_only_the_exact_bearer_token_is_authorized(self):
        self.assertTrue(sms_webhook.authorized(f"Bearer {TOKEN}", WEBHOOK_ENV))
        self.assertTrue(sms_webhook.authorized(f"bearer  {TOKEN} ", WEBHOOK_ENV))
        for header in (None, "", TOKEN, f"Basic {TOKEN}", f"Bearer {TOKEN}x", "Bearer "):
            self.assertFalse(sms_webhook.authorized(header, WEBHOOK_ENV), header)
        self.assertFalse(sms_webhook.authorized(f"Bearer {TOKEN}", {}))


class ParseAndStoreTests(unittest.TestCase):
    def test_pz_format_gives_code_and_the_sms_timestamp(self):
        when = warsaw(2026, 12, 14, 3, 15, 7)
        self.assertEqual(sms_webhook.parse_pz_sms(pz_sms(when)), ("12345678", when.timestamp()))

    def test_other_codes_are_refused(self):
        for text in ("Twój kod BLIK: 123456", "Kod: 12345678", "Bank: kod 87654321",
                     None, 12345678, "14.12.2026 godz. 03:15:07 Kod: 123456"):
            self.assertIsNone(sms_webhook.parse_pz_sms(text), text)

    def test_only_code_and_timestamp_are_written_privately(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "pz-sms-code.json"
            text = pz_sms(warsaw(2026, 12, 14, 3, 15, 7))
            self.assertEqual(sms_webhook.record_sms(text, path, now=lambda: 5.0), sms_webhook.STORED)
            data = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(set(data), {"code", "sms_timestamp", "received_at"})
            self.assertNotIn("Profil", path.read_text(encoding="utf-8"))
            if os.name == "posix":
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(sms_webhook.record_sms("hello", path), sms_webhook.NOT_A_PZ_SMS)
            sms_webhook.forget(path)
            self.assertFalse(path.exists())


class WebhookProviderTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.path = Path(self.directory.name) / "pz-sms-code.json"
        self.sent_at = warsaw(2026, 12, 14, 3, 15, 7).timestamp()

    def tearDown(self):
        self.directory.cleanup()

    def provider(self, now):
        return sms_webhook.WebhookSMSProvider(self.path, wall_clock=lambda: now)

    def test_no_file_means_no_code_yet(self):
        self.assertEqual(self.provider(self.sent_at).get_latest_pz_code(0).status, "no_current_otp")

    def test_fresh_code_is_found_once(self):
        sms_webhook.record_sms(pz_sms(warsaw(2026, 12, 14, 3, 15, 7)), self.path)
        provider = self.provider(self.sent_at + 10)
        result = provider.get_latest_pz_code(self.sent_at - 5)
        self.assertEqual((result.status, result.code), ("found", "12345678"))
        used = provider.get_latest_pz_code(self.sent_at - 5, {"12345678"})
        self.assertEqual(used.status, "no_current_otp")

    def test_code_from_before_this_attempt_or_too_old_is_stale(self):
        sms_webhook.record_sms(pz_sms(warsaw(2026, 12, 14, 3, 15, 7)), self.path)
        self.assertEqual(
            self.provider(self.sent_at + 10).get_latest_pz_code(self.sent_at + 60).status,
            "stale_otp")
        self.assertEqual(
            self.provider(self.sent_at + 301).get_latest_pz_code(self.sent_at - 5).status,
            "stale_otp")

    def test_damaged_file_is_ignored(self):
        self.path.write_text("{not json", encoding="utf-8")
        self.assertEqual(self.provider(self.sent_at).get_latest_pz_code(0).status, "no_current_otp")


class ContainerCredentialTests(unittest.TestCase):
    def env(self, directory, password="s3cret!\n"):
        path = Path(directory) / "pz_password"
        if password is not None:
            path.write_text(password, encoding="utf-8")
        return {container_pz.USERNAME_ENV: "person", container_pz.PASSWORD_FILE_ENV: str(path),
                **WEBHOOK_ENV}

    def test_enabled_needs_credentials_and_webhook(self):
        with tempfile.TemporaryDirectory() as directory:
            env = self.env(directory)
            self.assertTrue(container_pz.enabled(env))
            self.assertFalse(container_pz.enabled({k: v for k, v in env.items()
                                                   if k != sms_webhook.TOKEN_ENV}))
            self.assertFalse(container_pz.enabled({k: v for k, v in env.items()
                                                   if k != container_pz.USERNAME_ENV}))

    def test_password_is_read_from_the_secret_file(self):
        with tempfile.TemporaryDirectory() as directory:
            self.assertEqual(container_pz.load_credentials(self.env(directory)), ("person", "s3cret!"))

    def test_missing_or_empty_secret_fails_closed(self):
        for password in (None, "", "\n"):
            with tempfile.TemporaryDirectory() as directory, self.subTest(password=password):
                with self.assertRaises(CredentialNotFound):
                    container_pz.load_credentials(self.env(directory, password))

    def test_relogin_helper_prefers_the_container_secret_over_the_keyring(self):
        with tempfile.TemporaryDirectory() as directory, \
                mock.patch.dict(os.environ, self.env(directory)):
            store = mock.Mock()
            self.assertEqual(session.load_pz_credentials({}, store=store), ("person", "s3cret!"))
            store.get.assert_not_called()


class ContainerAppTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        password = Path(self.directory.name) / "pz_password"
        password.write_text("s3cret", encoding="utf-8")
        self.env = {container_pz.USERNAME_ENV: "person",
                    container_pz.PASSWORD_FILE_ENV: str(password), **WEBHOOK_ENV}
        app.AppHandler.logger = mock.Mock()

    def tearDown(self):
        self.directory.cleanup()

    def test_container_offers_profil_zaufany_only_when_configured(self):
        with mock.patch.object(app, "SERVICE_MODE", True):
            self.assertEqual(app.supported_login_methods(), ("mobywatel",))
            with mock.patch.dict(os.environ, self.env):
                self.assertEqual(app.supported_login_methods(), ("profil_zaufany",))
                self.assertTrue(app.container_pz_mode())

    def test_startup_switches_the_config_to_container_profil_zaufany(self):
        config_file = Path(self.directory.name) / "config.json"
        config_file.write_text(json.dumps({"login_method": "mobywatel"}), encoding="utf-8")
        with mock.patch.object(app, "SERVICE_MODE", True), \
                mock.patch.dict(os.environ, self.env), \
                mock.patch.object(app.notifier, "CONFIG_FILE", config_file):
            app.drop_unsupported_login_method(mock.Mock())
        saved = json.loads(config_file.read_text(encoding="utf-8"))
        self.assertEqual((saved["login_method"], saved["pz_username"]), ("profil_zaufany", "person"))

    def post_sms(self, body, authorization=f"Bearer {TOKEN}"):
        raw = json.dumps(body).encode()
        handler = make_handler(app.AppHandler, "/pz-sms", {
            "Host": GOOD_HOST, "Content-Type": "application/json",
            "Content-Length": str(len(raw)), "Authorization": authorization,
        })
        handler.rfile = io.BytesIO(raw)
        handler.do_POST()
        return handler.sent[-1][0]

    def post_raw(self, path, raw, content_type="text/plain", host=GOOD_HOST):
        handler = make_handler(app.AppHandler, path, {
            "Host": host, "Content-Type": content_type, "Content-Length": str(len(raw)),
        })
        handler.rfile = io.BytesIO(raw)
        handler.do_POST()
        return handler.sent[-1][0]

    def test_one_link_with_the_token_takes_the_sms_as_plain_text(self):
        path = Path(self.directory.name) / "pz-sms-code.json"
        text = pz_sms(warsaw(2026, 12, 14, 3, 15, 7), code="11223344").encode("utf-8")
        with mock.patch.dict(os.environ, WEBHOOK_ENV), \
                mock.patch.object(sms_webhook, "PZ_SMS_CODE_FILE", path):
            self.assertEqual(self.post_raw("/pz-sms/wrong-token", text), 401)
            self.assertEqual(self.post_raw("/pz-sms/" + TOKEN, text, host="evil.example:8787"), 403)
            self.assertFalse(path.exists())
            self.assertEqual(self.post_raw("/pz-sms/" + TOKEN, text), 200)
            self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["code"], "11223344")
            self.assertEqual(self.post_raw("/pz-sms/" + TOKEN, b""), 422)
        self.assertNotIn(TOKEN, repr(app.AppHandler.logger.mock_calls))

    def test_a_negative_or_garbled_content_length_is_refused_without_reading(self):
        for length in ("-1", "abc"):
            handler = make_handler(app.AppHandler, "/pz-sms/" + TOKEN, {
                "Host": GOOD_HOST, "Content-Type": "text/plain", "Content-Length": length,
            })
            handler.rfile = mock.Mock()
            with mock.patch.dict(os.environ, WEBHOOK_ENV):
                handler.do_POST()
            self.assertEqual(handler.sent[-1][0], 400)
            handler.rfile.read.assert_not_called()

    def test_body_text_extraction(self):
        self.assertEqual(sms_webhook.text_from_body(b'{"text": "abc"}'), "abc")
        self.assertEqual(sms_webhook.text_from_body("Kod: 1".encode()), "Kod: 1")
        self.assertIsNone(sms_webhook.text_from_body(b"\xff\xfe"))
        self.assertTrue(sms_webhook.is_webhook_path("/pz-sms/abc?x=1"))
        self.assertFalse(sms_webhook.is_webhook_path("/pz-smsx"))

    def test_endpoint_does_not_exist_without_a_token(self):
        with mock.patch.dict(os.environ, {sms_webhook.TOKEN_ENV: ""}):
            self.assertEqual(self.post_sms({"text": "x"}), 404)

    def test_endpoint_stores_a_pz_code_and_logs_neither_text_nor_code(self):
        path = Path(self.directory.name) / "pz-sms-code.json"
        text = pz_sms(warsaw(2026, 12, 14, 3, 15, 7), code="24681357")
        with mock.patch.dict(os.environ, WEBHOOK_ENV), \
                mock.patch.object(sms_webhook, "PZ_SMS_CODE_FILE", path):
            self.assertEqual(self.post_sms({"text": text}, authorization="Bearer wrong"), 401)
            self.assertFalse(path.exists())
            self.assertEqual(self.post_sms({"text": "Twój kod BLIK: 123456"}), 422)
            self.assertEqual(self.post_sms({"text": text}), 200)
            self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["code"], "24681357")
        logged = repr(app.AppHandler.logger.mock_calls)
        self.assertNotIn("24681357", logged)
        self.assertNotIn(TOKEN, logged)


if __name__ == "__main__":
    unittest.main()
