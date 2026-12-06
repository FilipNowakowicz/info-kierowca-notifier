"""Exercise slot alert delivery through the poller with mocked endpoints."""

import json
import logging
import ssl
import tempfile
import time
import unittest
import urllib.error
from contextlib import ExitStack, nullcontext
from email.message import Message
from email.utils import formatdate
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from info_kierowca_notifier import app, client, notifier, tls_transport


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
        self.prepare_https = tls_transport.prepare_opener
        self.prepare = stack.enter_context(patch.object(tls_transport, "prepare_opener"))
        self.push = self.prepare.return_value.open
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
        self.assertIn("outcome=push_failed", "\n".join(failed.output))
        self.assertIn("outcome=push_sent status=200", "\n".join(succeeded.output))
        self.booking.assert_called_once()
        self.assertEqual(self.portal.call_count, 6)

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

    def test_return_to_fastest_does_not_repeat_a_continuously_eligible_slot(self):
        self.push.return_value = accepted()
        self.poll()
        self.exams.append({**self.exam, "theoryDateTime": "2099-10-01T09:00:00"})
        self.poll()
        self.exams = [self.exam]
        self.poll()

        self.assertEqual(self.push.call_count, 2)
        self.assertEqual(self.booking.call_count, 3)

    def test_legacy_marker_still_suppresses_duplicate_alerts(self):
        self.status["last_push_signature"] = ["WORD Test", "Theoretical", self.exam["theoryDateTime"]]
        notifier.save_status(self.status)
        self.status = notifier.load_status()
        self.poll()

        self.push.assert_not_called()
        self.booking.assert_not_called()

    def test_pre_post_tls_timeout_can_retry_after_restart(self):
        self.prepare.side_effect = self.prepare_https
        opener = Mock()
        opener.open.return_value = accepted()
        with patch.object(tls_transport, "_resolved_context", side_effect=[TimeoutError(), (None, "fixture")]), \
             patch.object(tls_transport.urllib.request, "build_opener", return_value=opener):
            self.poll()
            opener.open.assert_not_called()
            self.status = notifier.load_status()
            self.poll()

        opener.open.assert_called_once()
        self.booking.assert_called_once()

    def test_uncertain_timeout_is_terminal_for_the_slot_across_restart(self):
        timeout = urllib.error.URLError(TimeoutError("response was not received"))
        self.prepare.side_effect = self.prepare_https
        opener = Mock()
        opener.open.side_effect = timeout
        with patch.object(tls_transport, "_resolved_context", return_value=(None, "fixture")), \
             patch.object(tls_transport.urllib.request, "build_opener", return_value=opener):
            with self.assertLogs(self.logger, level="INFO") as logs:
                self.poll()
            self.status = notifier.load_status()
            self.exams = []
            self.poll()
            self.exams = [self.exam]
            self.poll()

        opener.open.assert_called_once()
        self.assertEqual(self.booking.call_count, 2)
        self.assertIn("outcome=push_delivery_unknown", "\n".join(logs.output))
        self.assertNotIn("outcome=push_sent", "\n".join(logs.output))

    def test_certificate_failure_in_preparation_does_not_retry_or_publish(self):
        self.prepare.side_effect = ssl.SSLCertVerificationError("synthetic certificate error")
        self.poll()
        self.poll()

        self.prepare.assert_called_once()
        self.push.assert_not_called()

    def test_gateway_errors_do_not_retry_an_ambiguous_publish(self):
        for status in (502, 504):
            with self.subTest(status=status):
                self.status = notifier.empty_status()
                self.push.reset_mock()
                self.push.side_effect = [http_error(status), accepted()]
                with self.assertLogs(self.logger, level="INFO") as logs:
                    self.poll()
                self.poll()

                self.push.assert_called_once()
                self.assertIn("outcome=push_delivery_unknown", "\n".join(logs.output))

    def test_connection_refused_can_be_retried(self):
        self.push.side_effect = [urllib.error.URLError(ConnectionRefusedError()), accepted()]
        self.poll()
        self.poll()

        self.assertEqual(self.push.call_count, 2)
        self.booking.assert_called_once()

    def test_in_flight_alert_is_not_replayed_after_a_restart(self):
        self.push.side_effect = SystemExit
        with self.assertRaises(SystemExit):
            self.poll()
        self.status = notifier.load_status()
        self.poll()

        self.push.assert_called_once()

    def test_failed_attempt_persistence_skips_sending_without_gating_booking(self):
        save_status = notifier.save_status
        with patch.object(notifier, "save_status", side_effect=[OSError(), None]):
            with self.assertLogs(self.logger, level="WARNING") as logs:
                self.poll()

        self.push.assert_not_called()
        self.booking.assert_called_once()
        self.assertIn("outcome=push_skipped reason=state_not_saved", "\n".join(logs.output))
        save_status(self.status)
        self.status = notifier.load_status()
        self.push.return_value = accepted()
        self.poll()
        self.push.assert_called_once()
        self.booking.assert_called_once()

    def test_429_waits_for_retry_after_across_restart(self):
        self.push.side_effect = [http_error(429, "900"), accepted()]
        self.poll()
        self.status = notifier.load_status()
        self.poll()
        self.poll()

        self.push.assert_called_once()
        self.poll()
        self.assertEqual(self.push.call_count, 2)
        self.assertEqual(self.portal.call_count, 8)
        self.booking.assert_called_once()

    def test_retry_after_date_applies_to_a_new_fastest_slot(self):
        self.push.side_effect = [http_error(429, formatdate(self.clock + 1260, usegmt=True)), accepted()]
        self.poll()
        self.exams.append({**self.exam, "theoryDateTime": "2099-10-01T09:00:00"})
        self.poll()

        self.push.assert_called_once()
        self.poll()
        self.assertEqual(self.push.call_count, 2)
        self.assertIn(b"09:00", self.push.call_args.args[0].data)
        self.assertEqual(self.booking.call_count, 2)

    def test_changed_topic_can_receive_the_same_slot_after_restart(self):
        self.push.return_value = accepted()
        self.poll()
        self.status = notifier.load_status()
        self.config["ntfy_topic"] = "synthetic-second-topic"
        self.poll()
        self.poll()

        self.assertEqual(self.push.call_count, 2)
        self.booking.assert_called_once()
        self.assertNotIn("synthetic-topic", notifier.STATUS_FILE.read_text(encoding="utf-8"))
        self.assertNotIn("synthetic-second-topic", notifier.STATUS_FILE.read_text(encoding="utf-8"))

    def test_topic_change_does_not_clear_the_publisher_cooldown(self):
        self.push.side_effect = [http_error(429, "800"), accepted()]
        self.poll()
        self.config["ntfy_topic"] = "synthetic-second-topic"
        self.status = notifier.load_status()
        self.poll()
        self.push.assert_called_once()
        self.poll()
        self.assertEqual(self.push.call_count, 2)

    def save_setup(self):
        handler = object.__new__(app.AppHandler)
        handler._read_json_body = Mock(return_value={})
        handler._send_json = Mock()

        def persist(_previous, config, _password):
            notifier.save_json(notifier.CONFIG_FILE, config)

        form_config = {key: value for key, value in self.config.items() if key != "notification_delivery_id"}
        with patch.object(app, "build_config", return_value=form_config), \
             patch.object(app, "persist_settings_credentials", side_effect=persist), \
             patch.object(app.AppHandler, "logger", self.logger), \
             patch.object(app.AppHandler, "dash_status", self.status), \
             patch.object(app.AppHandler, "wake_event", Mock()):
            handler._handle_setup()
        self.config = notifier.load_json(notifier.CONFIG_FILE)

    def test_account_reset_isolates_history_even_if_the_topic_is_reused(self):
        self.save_setup()
        self.push.return_value = accepted()
        self.poll()
        self.save_setup()
        self.poll()
        self.push.assert_called_once()

        app.reset_account_state(self.config, store=Mock(), logger=self.logger)
        self.save_setup()
        notifier.save_json(notifier.SESSION_FILE, {"cookies": {}})
        self.status = notifier.load_status()
        self.poll()

        self.assertEqual(self.push.call_count, 2)
        self.booking.assert_called_once()

    def test_account_reset_with_same_topic_keeps_publisher_cooldown(self):
        self.save_setup()
        self.push.side_effect = [http_error(429, "800"), accepted()]
        self.poll()
        app.reset_account_state(self.config, store=Mock(), logger=self.logger)
        self.save_setup()
        notifier.save_json(notifier.SESSION_FILE, {"cookies": {}})
        self.status = notifier.load_status()
        self.poll()
        self.push.assert_called_once()
        self.poll()
        self.assertEqual(self.push.call_count, 2)

    def test_missing_and_invalid_retry_after_use_later_polls(self):
        self.push.side_effect = [http_error(429), http_error(429, "invalid"), accepted()]
        for expected_attempts in (1, 2, 3):
            self.poll()
            self.assertEqual(self.push.call_count, expected_attempts)
        self.booking.assert_called_once()

    def test_retry_budget_survives_restart_and_a_missing_slot(self):
        self.push.side_effect = [http_error(503), http_error(503), http_error(503)]
        self.poll()
        self.poll()
        self.status = notifier.load_status()
        self.poll()
        self.exams = []
        self.poll()
        self.exams = [self.exam]
        self.poll()

        self.assertEqual(self.push.call_count, 3)

    def test_non_retryable_http_failure_stops_attempts(self):
        self.push.side_effect = [http_error(401)]
        self.poll()
        self.poll()

        self.push.assert_called_once()
        self.booking.assert_called_once()

    def test_redirect_is_not_treated_as_acceptance(self):
        self.push.side_effect = [http_error(302)]
        with self.assertLogs(self.logger, level="INFO") as logs:
            self.poll()
        self.poll()

        self.push.assert_called_once()
        self.assertFalse(self.prepare.call_args.kwargs["follow_redirects"])
        self.assertNotIn("outcome=push_sent", "\n".join(logs.output))

    def test_disabled_alerts_do_not_consume_attempts_or_gate_booking(self):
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
