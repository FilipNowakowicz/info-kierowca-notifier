"""Once the create click may have fired, nothing but a settled outcome or the
user lets the app book again: not time, not a restart, not a failed write."""
import io
import json
import os
import signal
import subprocess
import sys
import threading
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import test_reservation_unknown_outcome as base

from info_kierowca_notifier import app, notifier
from info_kierowca_notifier.booking import launch, reservation

OK = mock.Mock(ok=True)
FAILED = mock.Mock(ok=False)


class Killed(BaseException):
    """The helper is gone: no except or later line of the flow runs."""


class UnresolvedCase(base.CreateFlow):
    def setUp(self):
        super().setUp()
        for module, name, value in (
            (reservation, "CONFIG_FILE", self.config_file),
            (reservation, "RESCHEDULE_CONFIRM_COOLDOWN_FILE", self.gate_file),
            (launch, "RESCHEDULE_CONFIRM_COOLDOWN_FILE", self.gate_file),
        ):
            patcher = mock.patch.object(module, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def gate(self):
        return json.loads(self.gate_file.read_text(encoding="utf-8"))

    def age_gate(self, minutes):
        at = datetime.now(timezone.utc) - timedelta(minutes=minutes)
        self.gate_file.write_text(
            json.dumps({**self.gate(), "attempted_at": at.isoformat()}), encoding="utf-8")

    def can_book(self):
        with redirect_stdout(io.StringIO()):
            return launch._arm_confirm(mock.Mock(), {**base.CONFIG, **self.config()})

    def poll(self, outcome=OK):
        """What a (re)started app does before its poll; the push it sent, if any."""
        push = mock.Mock(return_value=outcome)
        with mock.patch.object(reservation, "push_ntfy", push), redirect_stdout(io.StringIO()):
            notifier.report_unresolved_booking(mock.Mock())
        return push.call_args and push.call_args.args[2]

    def save_settings(self, **changes):
        """Save the Settings page as it loads now, with `changes` made on it."""
        shown = self.config()
        form = {
            "organization_ids": [43], "category": 5, "exam_types": ["Practice"], **shown,
            "loaded_current_slot_date": shown["current_slot_date"],
            "loaded_auto_confirm_reschedule": shown["auto_confirm_reschedule"], **changes,
        }
        handler = app.AppHandler.__new__(app.AppHandler)
        handler._read_json_body = lambda: form
        handler._send_json = mock.Mock()
        with (
            mock.patch.object(notifier, "CONFIG_FILE", self.config_file),
            mock.patch.object(notifier, "SESSION_FILE", self.config_file.with_name("session.json")),
            mock.patch.object(app.AppHandler, "logger", mock.Mock()),
            mock.patch.object(app.AppHandler, "dash_status", {}),
            mock.patch.object(app.AppHandler, "wake_event", threading.Event()),
        ):
            handler._handle_setup()
        self.assertEqual(handler._send_json.call_args.args[0], 200, handler._send_json.call_args)

    def assert_user_can_resume(self):
        self.save_settings(auto_confirm_reschedule=False)
        self.assertFalse(self.can_book())
        self.save_settings(auto_confirm_reschedule=True)
        self.assertIsNone(self.poll())
        self.assertTrue(self.config()["auto_confirm_reschedule"])
        self.age_gate(16)
        self.assertTrue(self.can_book())


class HelperDiedTests(UnresolvedCase):
    def die(self, **where):
        with self.assertRaises(Killed):
            self.run_flow(None, **where)

    def test_dying_after_the_click_blocks_and_tells_the_user_once(self):
        for name in ("click_confirm_once", "observe_post_create"):
            with self.subTest(died_in=name):
                self.config_file.write_text(json.dumps(base.CONFIG), encoding="utf-8")
                self.die(**{name: mock.Mock(side_effect=Killed)})
                self.age_gate(60 * 24)
                self.assertFalse(self.can_book())
                body = self.poll()
                self.assertIn("may exist", body)
                self.assertIn("10:00", body)
                self.assertIn("first set your current exam date", body)
                self.assertIn("back on in Settings", body)
                self.assertFalse(self.config()["auto_confirm_reschedule"])
                self.assertIsNone(self.poll())
                self.assert_user_can_resume()

    def test_dying_while_the_new_reservation_is_checked_blocks_too(self):
        with self.assertRaises(Killed):
            self.run_flow({"status": 200, "ok": True}, "step5_reached",
                          confirm_reservation_state=mock.Mock(side_effect=Killed))
        self.age_gate(16)
        self.assertFalse(self.can_book())
        self.assertIn("may exist", self.poll())

    def test_a_helper_that_may_still_be_working_is_left_alone(self):
        self.die(observe_post_create=mock.Mock(side_effect=Killed))
        self.assertIsNone(self.poll())
        self.assertTrue(self.config()["auto_confirm_reschedule"])
        self.assertFalse(self.can_book())

    def test_a_container_start_does_not_wait_for_a_helper(self):
        for service_mode in (False, True):
            with self.subTest(service_mode=service_mode):
                self.die(observe_post_create=mock.Mock(side_effect=Killed))
                push = mock.Mock(return_value=OK)
                with mock.patch.object(notifier.paths, "SERVICE_MODE", service_mode), \
                     mock.patch.object(reservation, "push_ntfy", push), redirect_stdout(io.StringIO()):
                    notifier.report_unresolved_booking(mock.Mock(), starting=True)
                self.assertEqual(push.called, service_mode)

    def test_a_push_that_failed_is_repeated(self):
        self.die(observe_post_create=mock.Mock(side_effect=Killed))
        self.age_gate(8)
        self.assertTrue(self.poll(FAILED))
        self.assertTrue(self.poll())
        self.assertIsNone(self.poll())

    def test_the_block_does_not_need_config_json(self):
        self.die(observe_post_create=mock.Mock(side_effect=Killed))
        self.age_gate(16)
        with mock.patch.object(reservation, "turn_off_auto_confirm", return_value=False):
            self.assertIn("turn it off, save, and turn it on again", self.poll())
        self.assertTrue(self.config()["auto_confirm_reschedule"])
        self.assertFalse(self.can_book())
        self.assert_user_can_resume()

    def test_an_unreadable_gate_file_does_not_allow_a_booking(self):
        with mock.patch.object(reservation, "unresolved_booking", side_effect=PermissionError):
            self.assertFalse(self.can_book())

    def test_a_file_from_an_older_version_does_not_block(self):
        # 2.8.0 left CREATE_CLICKED after a plain refusal as well.
        self.gate_file.write_text(json.dumps(
            {"attempted_at": "2026-12-01T10:00:00+00:00", "outcome": "CREATE_CLICKED"}), encoding="utf-8")
        self.assertIsNone(self.poll())
        self.assertTrue(self.can_book())

    def test_the_loop_reports_before_its_first_poll(self):
        stop, order = threading.Event(), []
        with (
            mock.patch.object(reservation, "report_unresolved_booking",
                              side_effect=lambda **_: order.append("report")),
            mock.patch.object(notifier, "run_check",
                              side_effect=lambda *_: (order.append("poll"), stop.set())),
            mock.patch.object(notifier, "keep_booking_standby"),
            mock.patch.object(notifier, "save_status"),
        ):
            notifier.loop(mock.Mock(), {}, 60, stop)
        self.assertEqual(order, ["report", "poll"])

    @unittest.skipUnless(hasattr(signal, "SIGKILL"), "needs SIGKILL")
    def test_a_killed_process_leaves_the_block_for_the_next_one(self):
        # A container restart: the helper gets SIGKILL and only the files stay.
        code = (
            "import os, signal, sys\n"
            "from pathlib import Path\n"
            "from unittest import mock\n"
            "import test_reservation_unknown_outcome as base\n"
            "flow = base.CreateFlow()\n"
            "flow.config_file, flow.gate_file = map(Path, sys.argv[1:])\n"
            "flow.run_flow(None, observe_post_create=lambda *a, **k: os.kill(os.getpid(), signal.SIGKILL))\n"
        )
        env = {**os.environ, "PYTHONPATH": os.pathsep.join(filter(None, sys.path))}
        done = subprocess.run([sys.executable, "-c", code, str(self.config_file), str(self.gate_file)],
                              env=env, cwd=Path(__file__).parent, timeout=60)
        self.assertEqual(done.returncode, -signal.SIGKILL)
        self.age_gate(16)
        self.assertFalse(self.can_book())
        self.assertIn("may exist", self.poll())


class DateNotSavedTests(UnresolvedCase):
    def create_with_unwritable_config(self, **overrides):
        real = reservation.write_private_json

        def write(path, payload):
            if path == self.config_file:
                raise OSError("disk full")
            return real(path, payload)

        self.run_flow({"status": 200, "ok": True}, "step5_reached",
                      write_private_json=write, **overrides)

    def test_the_push_says_booking_stopped_and_which_date_to_set(self):
        self.create_with_unwritable_config()
        body = self.push.call_args.args[2]
        self.assertIn("Reserved", body)
        self.assertIn("could not save the new exam date", body)
        self.assertIn("to 12/12/2026 first", body)
        self.age_gate(16)
        self.assertFalse(self.can_book())
        self.poll()  # writable again: Settings shows the switch as off
        self.assertFalse(self.config()["auto_confirm_reschedule"])
        self.assert_user_can_resume()

    def test_a_failed_push_is_repeated_with_the_date(self):
        self.create_with_unwritable_config(push_ntfy=mock.Mock(return_value=FAILED))
        self.assertIn("to 12/12/2026 first", self.poll())
        self.assertIsNone(self.poll())


class SettledOutcomeTests(UnresolvedCase):
    def assert_search_goes_on(self):
        self.assertIsNone(self.poll())
        self.assertTrue(self.config()["auto_confirm_reschedule"])
        self.assertFalse(self.can_book())  # the 15-minute gate
        self.age_gate(16)
        self.assertTrue(self.can_book())

    def test_after_a_clear_refusal(self):
        self.run_flow({"status": 409, "ok": False, "message": "Termin zajęty"})
        self.assert_search_goes_on()

    def test_after_a_cancellation_by_the_portal(self):
        self.run_flow({"status": 200, "ok": True}, "step5_reached",
                      confirm_reservation_state=mock.Mock(
                          return_value=(reservation.RESERVATION_CANCELLED, "Brak miejsc")))
        self.assert_search_goes_on()

    def test_after_a_booking(self):
        self.run_flow({"status": 200, "ok": True}, "step5_reached")
        self.assert_search_goes_on()

    def test_when_the_final_button_was_never_clicked(self):
        self.run_flow(None, click_confirm_once=mock.Mock(return_value=None))
        self.assert_search_goes_on()


class SwitchedOffMeanwhileTests(UnresolvedCase):
    def run_with_real_click(self):
        """Run the flow; the scripts it sent to the page for the final click."""
        clicks = []

        def evaluate(_host, _port, js, target=None):
            if js == reservation.confirm_click_js("Zapisz i przejdź dalej"):
                clicks.append(js)
                return {"clicked": True}
            return False

        with mock.patch.object(reservation.cdp_client, "evaluate_in_page", evaluate):
            result = self.run_flow({"status": 409, "ok": False},
                                   click_confirm_once=reservation.click_confirm_once)
        return result, clicks

    def test_turning_auto_confirm_off_stops_the_final_click(self):
        self.config_file.write_text(
            json.dumps({**base.CONFIG, "auto_confirm_reschedule": False}), encoding="utf-8")
        result, clicks = self.run_with_real_click()
        self.assertEqual(clicks, [])
        self.assertEqual(result, reservation.SELECT_ON_SUMMARY)
        self.push.assert_not_called()
        self.assertIsNone(self.poll())

    def test_the_click_happens_while_it_is_on(self):
        _result, clicks = self.run_with_real_click()
        self.assertEqual(len(clicks), 1)


if __name__ == "__main__":
    unittest.main()
