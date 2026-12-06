"""Exercise slot alert delivery through the poller with mocked endpoints."""

import json
import logging
import tempfile
import time
import unittest
import urllib.error
from contextlib import ExitStack, nullcontext
from email.message import Message
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from info_kierowca_notifier import client, notifier, tls_transport


def http_error(status, retry_after=None):
    headers = Message()
    if retry_after is not None:
        headers["Retry-After"] = retry_after
    return urllib.error.HTTPError("https://example.test/fixture", status, "fixture", headers, None)


def accepted():
    return nullcontext(SimpleNamespace(status=200))


class SlotAlertDeliveryTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        for name, filename in (
            ("CONFIG_FILE", "config.json"), ("SESSION_FILE", "session.json"),
            ("STATUS_FILE", "status.json"), ("PAUSE_FILE", "paused"),
        ):
            stack.enter_context(patch.object(notifier, name, root / filename))
        self.config = {
            "organization_ids": [26],
            "category": 5,
            "profile_number": "synthetic-profile",
            "exam_types": ["Theoretical"],
            "ntfy_topic": "synthetic-topic",
            "current_slot_date": "2099-12-01",
            "phone_alerts": True,
        }
        notifier.save_json(notifier.SESSION_FILE, {"cookies": {}})
        self.exam = {
            "examType": "Theoretical",
            "theoryDateTime": "2099-10-01T10:00:00",
            "placeTheoryAmount": 2,
        }
        self.exams = [self.exam]
        self.status = notifier.load_status()
        self.logger = logging.getLogger("test.slot_delivery")
        self.clock = time.time()
        stack.enter_context(patch.object(notifier.time, "time", side_effect=lambda: self.clock))
        stack.enter_context(patch.object(notifier.auth_launch, "automatic_relogin_paused", return_value=False))
        stack.enter_context(patch.object(notifier, "build_search_organization_ids", return_value=[26] * 5))
        self.portal = stack.enter_context(patch.object(client, "do_request", side_effect=self.portal_response))
        self.push = stack.enter_context(patch.object(tls_transport, "urlopen"))
        self.booking = stack.enter_context(patch.object(notifier.booking_launch, "trigger_open_browser"))

    def portal_response(self, url, _session, *, method, json_body=None):
        if (url, method) == (client.REFRESH_URL, "GET"):
            return 204, b"", {}
        self.assertEqual((url, method), (client.SEARCH_URL, "POST"))
        body = [{"wordId": 26, "wordName": "WORD Test", "examCollectionForDay": self.exams}]
        return 200, json.dumps(body).encode("utf-8"), {}

    def poll(self, seconds=420):
        self.clock += seconds
        notifier.save_json(notifier.CONFIG_FILE, self.config)
        notifier.run_check(self.logger, self.status)

    def test_retries_a_503_then_deduplicates_an_accepted_alert(self):
        self.push.side_effect = [http_error(503), accepted()]
        with self.assertLogs(self.logger, level="INFO") as failed:
            self.poll()
        with self.assertLogs(self.logger, level="INFO") as succeeded:
            self.poll()
        self.poll()

        self.assertEqual(self.push.call_count, 2)
        self.assertNotIn("outcome=push_sent", "\n".join(failed.output))
        self.assertNotIn("outcome=slot_alert_sent", "\n".join(failed.output))
        self.assertIn("outcome=push_failed", "\n".join(failed.output))
        self.assertIn("outcome=push_sent status=200", "\n".join(succeeded.output))
        self.booking.assert_called_once()

    def test_network_failure_is_retried_on_the_next_poll(self):
        self.push.side_effect = [urllib.error.URLError(OSError("unreachable")), accepted()]
        self.poll()
        self.poll()
        self.poll()

        self.assertEqual(self.push.call_count, 2)
        self.booking.assert_called_once()

    def test_failed_alert_is_retried_after_a_restart(self):
        self.push.side_effect = [http_error(503), accepted()]
        self.poll()
        self.status = notifier.load_status()
        self.poll()

        self.assertEqual(self.push.call_count, 2)
        self.booking.assert_called_once()

    def test_success_survives_restart_and_rearms_after_slot_absence(self):
        self.push.return_value = accepted()
        self.poll()
        self.status = notifier.load_status()
        self.exam["placeTheoryAmount"] = 1
        self.poll()
        self.push.assert_called_once()
        self.booking.assert_called_once()
        self.exams = []
        self.poll()
        self.exams = [self.exam]
        self.poll()

        self.assertEqual(self.push.call_count, 2)
        self.assertEqual(self.booking.call_count, 2)

    def test_slot_returning_after_a_failed_alert_is_alerted_again(self):
        later = dict(self.exam)
        self.push.side_effect = [accepted(), http_error(503), accepted()]
        self.poll()
        self.exams = [{**self.exam, "theoryDateTime": "2099-09-01T10:00:00"}]
        self.poll()
        self.exams = [later]
        self.poll()

        self.assertEqual(self.push.call_count, 3)
        self.assertEqual(self.booking.call_count, 3)

    def test_legacy_marker_still_suppresses_duplicate_alerts(self):
        self.status["last_push_signature"] = ["WORD Test", "Theoretical", self.exam["theoryDateTime"]]
        notifier.save_status(self.status)
        self.status = notifier.load_status()
        self.poll()

        self.push.assert_not_called()
        self.booking.assert_not_called()

    def test_a_failed_browser_launch_is_retried_on_the_next_poll(self):
        self.push.return_value = accepted()
        self.booking.side_effect = [
            notifier.booking_launch.TRIGGER_LAUNCH_FAILED,
            notifier.booking_launch.TRIGGER_LAUNCHED,
        ]
        self.poll()
        self.poll()
        self.poll()

        self.push.assert_called_once()
        self.assertEqual(self.booking.call_count, 2)

    def test_disabled_alerts_do_not_gate_booking(self):
        self.config["phone_alerts"] = False
        self.poll()
        self.poll()

        self.push.assert_not_called()
        self.booking.assert_called_once()
        self.config["phone_alerts"] = True
        self.push.return_value = accepted()
        self.poll()
        self.push.assert_called_once()
        self.booking.assert_called_once()


if __name__ == "__main__":
    unittest.main()
