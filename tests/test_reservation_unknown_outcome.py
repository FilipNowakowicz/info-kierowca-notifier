"""A create request without a clear answer may have booked the slot.

A timeout or a 5xx says nothing about whether the reservation exists, so the
app must not create another one until the user has looked.
"""
import io
import json
import tempfile
import threading
import unittest
from contextlib import ExitStack, redirect_stdout
from pathlib import Path
from unittest import mock

from info_kierowca_notifier import app, notifier
from info_kierowca_notifier.booking import reservation

TARGET = json.dumps({
    "word": "WORD Łódź", "exam_type": "Theoretical",
    "datetime": "2026-12-12T10:00:00", "organization_id": 43,
})
CONFIG = {
    "ntfy_topic": "t", "current_slot_date": "2027-05-01", "profile_number": "1",
    "auto_select_slot": True, "auto_confirm_reschedule": True,
}


class CreateFlow(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.config_file = Path(tmp.name) / "config.json"
        self.config_file.write_text(json.dumps(CONFIG), encoding="utf-8")
        self.gate_file = Path(tmp.name) / "gate"

    def config(self):
        return json.loads(self.config_file.read_text(encoding="utf-8"))

    def run_flow(self, api_result, page_status="unknown", message="", **overrides):
        observer = mock.Mock()
        observer.start.return_value = observer
        observer.wait.return_value = api_result
        self.push = mock.Mock()
        replacements = {
            "CONFIG_FILE": self.config_file,
            "RESCHEDULE_CONFIRM_COOLDOWN_FILE": self.gate_file,
            "wait_and_expand_date": mock.Mock(return_value=True),
            "wait_and_select_slot": mock.Mock(return_value=True),
            "wait_and_click_enabled": mock.Mock(return_value=True),
            "wait_for_page_text": mock.Mock(return_value=True),
            "wait_and_click_radio_selector": mock.Mock(return_value=True),
            "summary_matches_target": mock.Mock(return_value=True),
            "reset_confirm_marker": mock.Mock(),
            "ReservationCreateObserver": mock.Mock(return_value=observer),
            "click_confirm_once": mock.Mock(return_value=reservation.CONFIRM_CLICKED),
            "observe_post_create": mock.Mock(return_value={"status": page_status, "message": message}),
            "read_payment_text": mock.Mock(return_value=[]),
            "remind_before_deadline": mock.Mock(),
            "push_ntfy": self.push,
            **overrides,
        }
        with ExitStack() as stack:
            for name, value in replacements.items():
                stack.enter_context(mock.patch.object(reservation, name, value))
            stack.enter_context(redirect_stdout(io.StringIO()))
            return reservation.try_select_target_slot("127.0.0.1", 9555, TARGET, confirm=True)


class UnknownOutcomeTests(CreateFlow):
    def assert_booking_stopped(self):
        config = self.config()
        self.assertIs(config["auto_confirm_reschedule"], False)
        # Everything else, the date included, is left as it was.
        self.assertEqual({**config, "auto_confirm_reschedule": True}, CONFIG)
        self.assertEqual(json.loads(self.gate_file.read_text(encoding="utf-8"))["outcome"], "UNKNOWN")
        self.push.assert_called_once()
        _topic, title, body = self.push.call_args.args
        self.assertNotIn("rejected", title + body)
        self.assertIn("may exist", body)
        self.assertIn("switched off", body)
        self.assertIn("current exam date", body)
        self.assertEqual(self.push.call_args.kwargs["click"], reservation.PAYMENT_URL)

    def test_a_server_error_or_timeout_stops_booking(self):
        for status in (401, 408, 500, 502, 503, 504):
            with self.subTest(status=status):
                self.config_file.write_text(json.dumps(CONFIG), encoding="utf-8")
                result = self.run_flow({"status": status, "ok": False, "message": ""})
                self.assertEqual(result, reservation.SELECT_SUBMITTED)
                self.assert_booking_stopped()

    def test_a_lost_connection_stops_booking(self):
        self.run_flow({"status": None, "ok": False, "network_error": "net::ERR_TIMED_OUT"})
        self.assert_booking_stopped()

    def test_no_answer_seen_stops_booking(self):
        for api_result in (None, {"observer_error": "socket closed"}):
            with self.subTest(api_result=api_result):
                self.config_file.write_text(json.dumps(CONFIG), encoding="utf-8")
                self.run_flow(api_result)
                self.assert_booking_stopped()

    def test_a_message_on_the_page_alone_is_not_a_refusal(self):
        # The page probe matches any text that mentions a reservation.
        self.run_flow(None, "portal_message", "Rezerwacja nie powiodła się")
        self.assert_booking_stopped()
        self.assertIn("Rezerwacja nie powiodła się", self.push.call_args.args[2])

    def test_a_failed_answer_is_not_overruled_by_the_page(self):
        self.run_flow({"status": 504, "ok": False, "message": ""}, "step5_reached")
        self.assert_booking_stopped()

    def test_the_user_is_told_when_the_switch_could_not_be_saved(self):
        with mock.patch.object(reservation, "turn_off_auto_confirm", return_value=False):
            self.run_flow({"status": 504, "ok": False, "message": ""})
        self.assertIn("turn it off, save, and turn it on again", self.push.call_args.args[2])
        self.assertNotIn("switched off", self.push.call_args.args[2])

    def test_a_refusal_with_the_confirmation_step_on_screen_is_unknown(self):
        self.run_flow({"status": 401, "ok": False, "message": ""}, "step5_reached")
        self.assert_booking_stopped()


class KnownOutcomeTests(CreateFlow):
    def test_a_clear_refusal_keeps_booking_on(self):
        for status in (400, 403, 409, 422, 429):
            with self.subTest(status=status):
                self.run_flow({"status": status, "ok": False, "message": "Termin zajęty"})
                self.assertEqual(self.config(), CONFIG)
                self.assertIn("rejected", self.push.call_args.args[1])

    def test_a_created_reservation_keeps_booking_on(self):
        self.run_flow({"status": 200, "ok": True}, "step5_reached")
        self.assertEqual(self.config(), {**CONFIG, "current_slot_date": "2026-12-12"})

    def test_step5_without_an_observed_answer_still_counts_as_created(self):
        self.run_flow(None, "step5_reached")
        self.assertEqual(self.config(), {**CONFIG, "current_slot_date": "2026-12-12"})


class LostClickTests(unittest.TestCase):
    def click(self, evaluate):
        clock = [0]
        with redirect_stdout(io.StringIO()):
            return reservation.click_confirm_once(
                "h", 1, "Zapisz i przejdź dalej", timeout=5, evaluate=evaluate,
                sleep=lambda seconds: clock.__setitem__(0, clock[0] + seconds),
                monotonic=lambda: clock[0],
            )

    def test_a_click_whose_result_can_never_be_read_counts_as_clicked(self):
        clicks = []

        def evaluate(_host, _port, js, target=None):
            if js != reservation.confirm_marker_js("get"):
                clicks.append(js)
                raise TimeoutError("no reply to the click")
            if clicks:
                raise TimeoutError("page no longer answers")
            return False

        self.assertEqual(self.click(evaluate), reservation.CONFIRM_ALREADY_CLICKED)
        self.assertEqual(len(clicks), 1)

    def test_a_click_the_page_says_never_fired_is_not_one(self):
        def evaluate(_host, _port, js, target=None):
            if js != reservation.confirm_marker_js("get"):
                raise TimeoutError("no reply to the click")
            return False

        self.assertIsNone(self.click(evaluate))


class StaleSettingsPageTests(unittest.TestCase):
    FORM = {
        "profile_number": "1", "ntfy_topic": "topic", "organization_ids": [43], "category": 5,
        "exam_types": ["Practice"], "current_slot_date": "2027-05-01",
        "auto_select_slot": True, "auto_confirm_reschedule": True,
    }

    def save(self, on_disk, form):
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "config.json"
            config.write_text(json.dumps(on_disk), encoding="utf-8")
            handler = app.AppHandler.__new__(app.AppHandler)
            handler._read_json_body = lambda: dict(form)
            handler._send_json = mock.Mock()
            with (
                mock.patch.object(notifier, "CONFIG_FILE", config),
                mock.patch.object(notifier, "SESSION_FILE", Path(tmp) / "session.json"),
                mock.patch.object(app.AppHandler, "logger", mock.Mock()),
                mock.patch.object(app.AppHandler, "dash_status", {}),
                mock.patch.object(app.AppHandler, "wake_event", threading.Event()),
            ):
                handler._handle_setup()
            self.assertEqual(handler._send_json.call_args.args[0], 200)
            return json.loads(config.read_text(encoding="utf-8"))["auto_confirm_reschedule"]

    STOPPED = {**FORM, "auto_confirm_reschedule": False}

    def test_a_page_opened_before_the_stop_does_not_turn_booking_back_on(self):
        self.assertFalse(self.save(self.STOPPED, {**self.FORM, "loaded_auto_confirm_reschedule": True}))

    def test_the_user_can_turn_it_back_on(self):
        self.assertTrue(self.save(self.STOPPED, {**self.FORM, "loaded_auto_confirm_reschedule": False}))

    def test_the_form_sends_the_switch_it_was_loaded_with(self):
        self.assertIn("loaded_auto_confirm_reschedule: EXISTING_CONFIG", app.WIZARD_PAGE)


if __name__ == "__main__":
    unittest.main()
