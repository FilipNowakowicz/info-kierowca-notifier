"""Regressions for the state-handling bug hunt after #109 and #111."""
import logging
import tempfile
import threading
import time
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest import mock

from info_kierowca_notifier import notifier
from info_kierowca_notifier.auth.relogin_backoff import RetryBackoff
from info_kierowca_notifier.booking import launch as booking_launch
from info_kierowca_notifier.booking import reservation

LOGGER = logging.getLogger("test.windows_hardening")


class PollThreadSurvivalTests(unittest.TestCase):
    def test_a_failed_countdown_write_does_not_end_the_poll_thread(self):
        stop_event = threading.Event()
        checks = []

        def fake_run_check(_logger, _status):
            checks.append(time.monotonic())
            if len(checks) == 2:
                stop_event.set()

        with mock.patch.object(notifier, "run_check", side_effect=fake_run_check), \
             mock.patch.object(notifier, "configured_poll_interval", return_value=0.05), \
             mock.patch.object(notifier, "is_paused", return_value=False), \
             mock.patch.object(notifier, "save_status", side_effect=PermissionError(13, "in use")), \
             self.assertLogs(LOGGER, level="ERROR") as logs:
            notifier.loop(LOGGER, {}, stop_event=stop_event)

        self.assertEqual(len(checks), 2)
        self.assertIn("outcome=status_write_failed", "\n".join(logs.output))

    def test_a_hand_edited_interval_falls_back_instead_of_raising(self):
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.json"
            with mock.patch.object(notifier, "CONFIG_FILE", config):
                for body in ('{"poll_interval_seconds": "60"}', "{not json", "[]",
                             '{"poll_interval_seconds": true}'):
                    config.write_text(body, encoding="utf-8")
                    self.assertEqual(notifier.configured_poll_interval(420), 420, body)
                config.write_text('{"poll_interval_seconds": 60}', encoding="utf-8")
                self.assertEqual(notifier.configured_poll_interval(420), 60)


class SessionWriteBackTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.session_file = Path(directory.name) / "session.json"
        patcher = mock.patch.object(notifier, "SESSION_FILE", self.session_file)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_relogin_during_the_poll_is_not_overwritten(self):
        notifier.save_json(self.session_file, {"cookies": {"a": "old"}, "captured_at": 1})
        polled = notifier.load_json(self.session_file)
        notifier.save_json(self.session_file, {"cookies": {"a": "fresh"}, "captured_at": 2})
        polled["cookies"]["a"] = "refreshed-old"
        self.assertFalse(notifier.save_refreshed_session(polled))
        self.assertEqual(notifier.load_json(self.session_file)["cookies"]["a"], "fresh")

    def test_a_reset_during_the_poll_is_not_undone(self):
        notifier.save_json(self.session_file, {"cookies": {}, "captured_at": 1})
        polled = notifier.load_json(self.session_file)
        self.session_file.unlink()
        self.assertFalse(notifier.save_refreshed_session(polled))
        self.assertFalse(self.session_file.exists())

    def test_an_unchanged_session_is_written_back(self):
        notifier.save_json(self.session_file, {"cookies": {"a": "old"}, "captured_at": 1})
        polled = notifier.load_json(self.session_file)
        polled["cookies"]["a"] = "refreshed"
        self.assertTrue(notifier.save_refreshed_session(polled))
        self.assertEqual(notifier.load_json(self.session_file)["cookies"]["a"], "refreshed")


    def test_a_corrupt_session_file_is_replaced_with_the_refreshed_one(self):
        self.session_file.write_text("{truncated", encoding="utf-8")
        self.assertTrue(notifier.save_refreshed_session({"cookies": {"a": "new"}, "captured_at": 1}))
        self.assertEqual(notifier.load_json(self.session_file)["cookies"]["a"], "new")


class BackoffCleanupTests(unittest.TestCase):
    def test_a_locked_backoff_file_does_not_raise_from_success_or_checks(self):
        with tempfile.TemporaryDirectory() as directory:
            backoff = RetryBackoff(Path(directory) / "relogin-backoff.json")
            backoff.record_failure("sms_timeout")
            backoff.path.write_text("corrupt", encoding="utf-8")
            with mock.patch.object(Path, "unlink", side_effect=PermissionError(13, "in use")):
                backoff.record_success()
                self.assertEqual(backoff.consecutive_failures(), 0)

class ConfirmCooldownReleaseTests(unittest.TestCase):
    def _main(self, argv, **patches):
        """Run main() and return (release mock, exception raised or None)."""
        error = None
        with ExitStack() as stack:
            stack.enter_context(mock.patch.object(reservation, "configure_output"))
            release = stack.enter_context(mock.patch.object(reservation, "release_confirm_cooldown"))
            stack.enter_context(mock.patch("sys.argv", ["reservation", *argv]))
            for name, value in patches.items():
                stack.enter_context(mock.patch.object(reservation, name, value))
            try:
                reservation.main()
            except (SystemExit, RuntimeError) as exc:
                error = exc
        return release, error

    def test_an_exit_before_any_submit_releases_the_gate(self):
        missing = Path(tempfile.gettempdir()) / "ikw-no-such-session.json"
        with mock.patch.object(reservation.cdp_client, "SESSION_FILE", missing):
            release, _error = self._main(["--target-slot", "{}", "--auto-select-slot", "--confirm-reschedule"])
        release.assert_called_once()

    def test_a_failed_krok_1_releases_the_gate(self):
        release, _error = self._main(
            ["--target-slot", "{}", "--auto-select-slot", "--confirm-reschedule"],
            _open_and_drive=mock.Mock(return_value=None),
        )
        release.assert_called_once()

    def test_a_crash_after_the_hand_off_keeps_the_gate_armed(self):
        def handed_off_then_crash(_args, progress):
            progress["handed_off"] = True
            raise RuntimeError("socket lost after the create click")

        release, error = self._main(
            ["--target-slot", "{}", "--auto-select-slot", "--confirm-reschedule"],
            _open_and_drive=handed_off_then_crash,
        )
        self.assertIsInstance(error, RuntimeError)
        release.assert_not_called()

    def test_no_confirm_flag_never_touches_the_gate(self):
        release, _error = self._main(["--target-slot", "{}"], _open_and_drive=mock.Mock(return_value=None))
        release.assert_not_called()


class BrowserLaunchTests(unittest.TestCase):
    def _trigger(self, popen):
        config = {"auto_select_slot": True, "auto_confirm_reschedule": True}
        hit = {"word": "WORD Test", "exam_type": "Practice", "datetime": "2099-08-10T12:30:00"}
        with tempfile.TemporaryDirectory() as directory, \
             mock.patch.object(booking_launch, "RESCHEDULE_LOG_FILE", Path(directory) / "reschedule.log"), \
             mock.patch.object(booking_launch.chrome, "chrome_available", return_value=True), \
             mock.patch.object(booking_launch.urllib.request, "urlopen", side_effect=OSError("closed")), \
             mock.patch.object(booking_launch, "confirm_reschedule_cooldown_active", return_value=False), \
             mock.patch.object(booking_launch.open_logged_in_browser, "record_confirm_cooldown", return_value=True), \
             mock.patch.object(booking_launch.open_logged_in_browser, "release_confirm_cooldown") as release, \
             mock.patch.object(booking_launch.subprocess, "Popen", popen):
            return booking_launch.trigger_open_browser(LOGGER, config, target_hit=hit), release

    def test_a_spawn_failure_releases_the_confirm_gate(self):
        outcome, release = self._trigger(mock.Mock(side_effect=OSError("no exe")))
        self.assertEqual(outcome, booking_launch.TRIGGER_LAUNCH_FAILED)
        release.assert_called_once()

    def test_a_log_header_failure_still_counts_as_launched(self):
        class FullLog:
            def write(self, _data):
                raise OSError(28, "No space left on device")

            def close(self):
                raise OSError(28, "No space left on device")

        popen = mock.Mock()
        with mock.patch.object(booking_launch, "open", return_value=FullLog(), create=True):
            outcome, release = self._trigger(popen)
        self.assertEqual(outcome, booking_launch.TRIGGER_LAUNCHED)
        self.assertIs(popen.call_args.kwargs["stdout"], booking_launch.subprocess.DEVNULL)
        release.assert_not_called()


class ConfirmCooldownOwnershipTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.gate = Path(directory.name) / "reschedule-confirm-cooldown"
        patcher = mock.patch.object(reservation, "RESCHEDULE_CONFIRM_COOLDOWN_FILE", self.gate)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_the_launch_time_gate_is_released(self):
        self.assertTrue(reservation.record_confirm_cooldown("LAUNCHED"))
        self.assertTrue(reservation.release_confirm_cooldown())
        self.assertFalse(self.gate.exists())

    def test_a_gate_armed_for_a_submit_attempt_stays_armed(self):
        for outcome in ("PENDING", "CREATE_CLICKED"):
            self.assertTrue(reservation.record_confirm_cooldown(outcome))
            self.assertFalse(reservation.release_confirm_cooldown())
            self.assertTrue(self.gate.exists())

    def test_an_unreadable_gate_stays_armed(self):
        self.gate.write_text("not json", encoding="utf-8")
        self.assertFalse(reservation.release_confirm_cooldown())
        self.assertTrue(self.gate.exists())

    def test_no_gate_is_nothing_to_release(self):
        self.assertTrue(reservation.release_confirm_cooldown())


if __name__ == "__main__":
    unittest.main()
