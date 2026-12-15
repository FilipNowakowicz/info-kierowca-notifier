"""How the app logs in, shown on the dashboard and in Settings (2026-12-15)."""
import json
import os
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

from info_kierowca_notifier import app, notifier, paths
from info_kierowca_notifier.auth import container_pz, sms_webhook
from info_kierowca_notifier.web import localization, server


TOKEN = "t" * 32
PZ_SMS = "Operacja z dnia 15.12.2026 godz. 18:19:12. Kod: 12345678 Profil Zaufany"


class AuthStatusTests(unittest.TestCase):
    def test_profil_zaufany_with_the_phone(self):
        logged_in = time.time()
        status = notifier.auth_status({"login_method": "profil_zaufany"}, logged_in,
                                      sms_via_phone=True, last_sms_at=logged_in - 5)
        self.assertEqual((status["method"], status["automatic"], status["sms_source"]),
                         ("profil_zaufany", True, "phone"))
        next_login = datetime.fromisoformat(status["next_login_at"]).timestamp()
        self.assertAlmostEqual(next_login - logged_in, notifier.SESSION_ESTIMATED_LIFETIME_SECONDS
                               - notifier.PZ_PROACTIVE_RELOGIN_LEAD_SECONDS, delta=1)
        self.assertIsNotNone(status["last_sms_at"])

    def test_profil_zaufany_with_google_messages_and_no_session(self):
        status = notifier.auth_status({"login_method": "profil_zaufany"}, None, sms_via_phone=False)
        self.assertEqual(status["sms_source"], "google_messages")
        self.assertIsNone(status["logged_in_at"])
        self.assertIsNone(status["next_login_at"])
        self.assertIsNone(status["last_sms_at"])

    def test_no_next_login_when_automatic_login_is_off(self):
        status = notifier.auth_status({"login_method": "profil_zaufany", "auto_refresh_chrome": False},
                                      time.time(), sms_via_phone=True)
        self.assertFalse(status["automatic"])
        self.assertIsNone(status["next_login_at"])

    def test_mobywatel_and_bad_timestamps(self):
        status = notifier.auth_status({}, True)
        self.assertEqual(status["method"], "mobywatel")
        self.assertIsNone(status["logged_in_at"])
        self.assertIsNone(status["sms_source"])

    def test_unconvertible_timestamps_never_break_a_check(self):
        for value in (0, -5, 10 ** 20):
            status = notifier.auth_status({"login_method": "profil_zaufany"}, value, sms_via_phone=True,
                                          last_sms_at=10 ** 20)
            self.assertIsNone(status["logged_in_at"])
            self.assertIsNone(status["next_login_at"])
            self.assertIsNone(status["last_sms_at"])

    def test_empty_status_has_the_new_keys(self):
        empty = paths.empty_status()
        self.assertIsNone(empty["auth"])


class LastSmsTests(unittest.TestCase):
    def test_a_stored_sms_records_only_its_time(self):
        with tempfile.TemporaryDirectory() as d:
            code, last = Path(d) / "code.json", Path(d) / "last.json"
            self.assertEqual(sms_webhook.record_sms(PZ_SMS, path=code, now=lambda: 1234.5, last_path=last),
                             sms_webhook.STORED)
            self.assertEqual(json.loads(last.read_text(encoding="utf-8")), {"received_at": 1234.5})
            self.assertEqual(sms_webhook.last_received_at(last), 1234.5)
            sms_webhook.forget(code)
            self.assertTrue(last.exists())
            self.assertEqual(sms_webhook.record_sms("hello", path=code, last_path=last),
                             sms_webhook.NOT_A_PZ_SMS)
            self.assertEqual(sms_webhook.last_received_at(last), 1234.5)

    def test_missing_or_damaged_file(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "last.json"
            self.assertIsNone(sms_webhook.last_received_at(path))
            path.write_text("{", encoding="utf-8")
            self.assertIsNone(sms_webhook.last_received_at(path))
            path.write_text(json.dumps({"received_at": True}), encoding="utf-8")
            self.assertIsNone(sms_webhook.last_received_at(path))


class SettingsPageTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        password = Path(self.directory.name) / "pz_password"
        password.write_text("s3cret", encoding="utf-8")
        self.env = {container_pz.USERNAME_ENV: "person.name@example.com",
                    container_pz.PASSWORD_FILE_ENV: str(password), sms_webhook.TOKEN_ENV: TOKEN}

    def tearDown(self):
        self.directory.cleanup()

    def test_mask_account(self):
        self.assertEqual(app.mask_account("person.name@example.com"), "pe•••@example.com")
        self.assertEqual(app.mask_account("abc"), "a•••")
        self.assertEqual(app.mask_account(""), "—")

    def test_container_profil_zaufany_shows_the_card_not_mobywatel(self):
        with mock.patch.object(app, "SERVICE_MODE", True), mock.patch.dict(os.environ, self.env):
            page = app.render_wizard({"login_method": "profil_zaufany", "ntfy_topic": "t"}).decode("utf-8")
        self.assertIn('class="auth-card"', page)
        self.assertIn("pe•••@example.com", page)
        self.assertNotIn("person.name@example.com", page)
        self.assertNotIn(app.MOBYWATEL_OPTION, page)
        self.assertIn(app.PZ_OPTION, page)
        self.assertIn("#settings-pz-fields", page)

    def test_container_mobywatel_and_desktop_are_unchanged(self):
        with mock.patch.object(app, "SERVICE_MODE", True), mock.patch.dict(os.environ, {}, clear=False):
            for key in self.env:
                os.environ.pop(key, None)
            page = app.render_wizard(None).decode("utf-8")
        self.assertNotIn('class="auth-card"', page)
        self.assertNotIn(app.PZ_OPTION, page)
        with mock.patch.object(app, "SERVICE_MODE", False):
            page = app.render_wizard(None).decode("utf-8")
        self.assertIn(app.CONTAINER_PZ_CARD_SLOT, page)
        self.assertIn(app.PZ_OPTION, page)
        self.assertIn(app.MOBYWATEL_OPTION, page)



class DashboardTests(unittest.TestCase):
    def test_dashboard_renders_status_pills(self):
        self.assertIn('id="status-pills"', server.PAGE)
        self.assertIn("renderStatusPills(data)", server.PAGE)

    def test_new_strings_are_translated(self):
        for text in ("SMS from phone", "Next automatic login",
                     "Stored as a Docker secret", "Logs in again automatically at"):
            self.assertIn(json.dumps(text), localization.LOCALIZATION_SCRIPT)


if __name__ == "__main__":
    unittest.main()
