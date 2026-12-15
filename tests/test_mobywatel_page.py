import tempfile
import unittest
from pathlib import Path

from info_kierowca_notifier.auth import qr_push


class CurrentCodeTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "mobywatel-code.json"

    def test_a_fresh_code_opens_the_app_and_an_old_one_does_not(self):
        self.assertTrue(qr_push.save_current_code(self.path, "tok_123", now=lambda: 1000.0))
        self.assertEqual(qr_push.current_link(self.path, now=lambda: 1100.0),
                         qr_push.DEEP_LINK_PREFIX + "tok_123")
        self.assertIsNone(qr_push.current_link(self.path, now=lambda: 1000.0 + qr_push.QR_LIFETIME_SECONDS))

    def test_forgotten_or_missing_code_gives_nothing(self):
        self.assertIsNone(qr_push.current_link(self.path))
        qr_push.save_current_code(self.path, "tok_123")
        qr_push.forget_current_code(self.path)
        self.assertIsNone(qr_push.current_link(self.path))
        qr_push.forget_current_code(self.path)  # already gone: no error

    def test_bad_tokens_are_not_saved(self):
        self.assertFalse(qr_push.save_current_code(self.path, "bad token\n"))
        self.assertFalse(self.path.exists())


class PageTests(unittest.TestCase):
    def test_page_redirects_and_offers_a_button(self):
        page = qr_push.open_app_page(qr_push.DEEP_LINK_PREFIX + "tok&<x>")
        self.assertIn("href='mobywatel://app/institutions?qrCode=tok&amp;&lt;x&gt;'", page)
        self.assertIn("location.replace", page)

    def test_without_a_code_the_page_says_so(self):
        page = qr_push.open_app_page(None)
        self.assertNotIn("mobywatel://", page)
        self.assertIn("No current login code", page)

    def test_page_url_comes_from_the_vpn_host_or_the_explicit_setting(self):
        self.assertEqual(
            qr_push.mobywatel_page_url({"INFO_KIEROWCA_ALLOWED_HOSTS": "box.tail.ts.net"}),
            "https://box.tail.ts.net/mobywatel",
        )
        self.assertEqual(
            qr_push.mobywatel_page_url({
                "INFO_KIEROWCA_ALLOWED_HOSTS": "box.tail.ts.net",
                "INFO_KIEROWCA_DASHBOARD_URL": "https://box.tail.ts.net:8443/",
            }),
            "https://box.tail.ts.net:8443/mobywatel",
        )
        self.assertIsNone(qr_push.mobywatel_page_url({}))
        self.assertIsNone(qr_push.mobywatel_page_url({"INFO_KIEROWCA_DASHBOARD_URL": "http://plain"}))


if __name__ == "__main__":
    unittest.main()
