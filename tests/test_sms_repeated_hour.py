"""Profil Zaufany codes in the hour that repeats when summer time ends."""
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from info_kierowca_notifier.auth import sms, sms_webhook

# 25 October 2026, 02:30 in Warsaw: first in summer time, then an hour later.
FIRST = datetime(2026, 10, 25, 0, 30, tzinfo=timezone.utc).timestamp()
SECOND = FIRST + timedelta(hours=1).total_seconds()


class RepeatedHourTests(unittest.TestCase):
    def test_a_forwarded_code_is_fresh_both_times(self):
        for sent in (FIRST, SECOND):
            with self.subTest(sent=sent), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "code.json"
                sms_webhook.record_sms("PZePUAP 25.10.2026 godz. 02:30:00 Kod: 12345678", path=path,
                                       now=lambda: sent + 5, last_path=Path(tmp) / "last.json")
                provider = sms_webhook.WebhookSMSProvider(path=path, wall_clock=lambda: sent + 10)
                result = provider.get_latest_pz_code(sent - 5)
                self.assertEqual((result.status, result.timestamp), ("found", sent))

    def test_a_code_in_google_messages_is_fresh_both_times(self):
        page = {"status": "candidates",
                "candidates": [{"date": "25.10.2026", "time": "02:30:00", "code": "12345678"}]}
        for sent in (FIRST, SECOND):
            provider = sms.GoogleMessagesWebProvider("h", 1, wall_clock=lambda: sent + 10)
            with (
                self.subTest(sent=sent),
                patch.object(provider, "find_or_create_target") as target,
                patch.object(sms.cdp_client, "call_function_in_target", return_value=page),
            ):
                target.return_value.url = sms.MESSAGES_URL
                self.assertEqual(provider.get_latest_pz_code(sent - 5).status, "found")

    def test_an_ordinary_time_does_not_depend_on_now(self):
        expected = datetime(2026, 7, 15, 10, 0, tzinfo=timezone.utc).timestamp()
        for near in (None, expected, expected + 86400):
            self.assertEqual(sms.warsaw_timestamp(2026, 7, 15, 12, 0, 0, near=near), expected)


if __name__ == "__main__":
    unittest.main()
