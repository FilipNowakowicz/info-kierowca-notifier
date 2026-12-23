"""The pre-warmed booking browser: its hand-over file, its heartbeat, when the
launcher uses it instead of a cold Chrome start, and the confirm gate."""
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from info_kierowca_notifier import notifier
from info_kierowca_notifier.booking import launch
from info_kierowca_notifier.booking import reservation

HIT = {
    "word": "PORD Gdańsk", "exam_type": "Practice", "datetime": "2027-01-08T11:30:00",
    "places": 1, "organization_id": 43, "exam_id": "e1",
}
BOOKING_ON = {"auto_open_browser": True, "auto_select_slot": True, "auto_confirm_reschedule": True}


class StateFiles(unittest.TestCase):
    """Every state file the standby touches, in a temporary folder."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.standby_file = self.dir / "booking-standby.json"
        self.trigger_file = self.dir / "booking-trigger.json"
        self.cooldown_file = self.dir / "reschedule-confirm-cooldown"
        for target in (
            patch.object(reservation, "BOOKING_STANDBY_FILE", self.standby_file),
            patch.object(reservation, "BOOKING_TRIGGER_FILE", self.trigger_file),
            patch.object(reservation, "RESCHEDULE_CONFIRM_COOLDOWN_FILE", self.cooldown_file),
            patch.object(launch, "RESCHEDULE_CONFIRM_COOLDOWN_FILE", self.cooldown_file),
        ):
            target.start()
            self.addCleanup(target.stop)

    def write_heartbeat(self, state=reservation.STANDBY_READY, age=0.0):
        self.standby_file.write_text(json.dumps({
            "pid": 1, "state": state, "organization_id": 43, "updated_at": time.time() - age,
        }), encoding="utf-8")

    def cooldown_outcome(self):
        if not self.cooldown_file.exists():
            return None
        return json.loads(self.cooldown_file.read_text(encoding="utf-8")).get("outcome")


class StandbyEnabledTests(unittest.TestCase):
    def test_on_by_default_only_in_the_container(self):
        config = {"auto_select_slot": True}
        with patch.object(reservation, "SERVICE_MODE", True):
            self.assertTrue(reservation.standby_enabled(config))
        with patch.object(reservation, "SERVICE_MODE", False):
            self.assertFalse(reservation.standby_enabled(config))

    def test_config_overrides_the_default(self):
        with patch.object(reservation, "SERVICE_MODE", False):
            self.assertTrue(reservation.standby_enabled({"auto_select_slot": True, "booking_standby": True}))
        with patch.object(reservation, "SERVICE_MODE", True):
            self.assertFalse(reservation.standby_enabled({"auto_select_slot": True, "booking_standby": False}))

    def test_needs_automatic_slot_selection_and_auto_open(self):
        with patch.object(reservation, "SERVICE_MODE", True):
            self.assertFalse(reservation.standby_enabled({}))
            self.assertFalse(reservation.standby_enabled({"auto_select_slot": True, "auto_open_browser": False}))

    def test_prefills_the_first_watched_centre(self):
        with tempfile.TemporaryDirectory() as tmp:
            centers = Path(tmp) / "word_centers.json"
            centers.write_text(json.dumps([{"id": 7, "name": "A"}, {"id": 43, "name": "PORD Gdańsk"}]),
                               encoding="utf-8")
            self.assertEqual(reservation.standby_center({"organization_ids": [43, 7]}, centers),
                             (43, "PORD Gdańsk"))
            self.assertEqual(reservation.standby_center({"organization_ids": [99]}, centers), (None, None))
            self.assertEqual(reservation.standby_center({}, centers), (None, None))


class HandOverFileTests(StateFiles):
    def test_a_hand_over_is_taken_once(self):
        reservation.write_trigger(HIT, True, True)
        taken = reservation.take_trigger()
        self.assertEqual(taken["target"], HIT)
        self.assertTrue(taken["auto_select"])
        self.assertTrue(taken["confirm"])
        self.assertIsNone(reservation.take_trigger())
        self.assertEqual(list(self.dir.iterdir()), [])

    def test_an_unreadable_hand_over_is_still_taken(self):
        self.trigger_file.write_text("{not json", encoding="utf-8")
        self.assertEqual(reservation.take_trigger(), {})
        self.assertFalse(self.trigger_file.exists())

    def test_heartbeat_freshness(self):
        self.assertIsNone(reservation.read_standby())
        self.write_heartbeat()
        self.assertEqual(reservation.read_standby()["state"], reservation.STANDBY_READY)
        self.write_heartbeat(age=reservation.STANDBY_FRESH_SECONDS + 1)
        self.assertIsNone(reservation.read_standby())
        self.standby_file.write_text("[]", encoding="utf-8")
        self.assertIsNone(reservation.read_standby())

    def test_heartbeat_file_lives_while_the_standby_runs(self):
        beat = reservation.StandbyHeartbeat(interval=0.05)
        beat.start()
        try:
            beat.set(reservation.STANDBY_READY, 43)
            data = reservation.read_standby()
            self.assertEqual((data["state"], data["organization_id"]), (reservation.STANDBY_READY, 43))
        finally:
            beat.stop()
        self.assertFalse(self.standby_file.exists())


class LaunchHandOverTests(StateFiles):
    def trigger(self, config, **kwargs):
        with (
            patch.object(launch.chrome, "chrome_available", return_value=True),
            patch.object(launch.subprocess, "Popen") as popen,
            patch.object(launch, "_port_busy", return_value=True),
        ):
            outcome = launch.trigger_open_browser(Mock(), config, target_hit=HIT, **kwargs)
        return outcome, popen

    def test_a_ready_standby_gets_the_hit_instead_of_a_new_chrome(self):
        self.write_heartbeat()
        outcome, popen = self.trigger(BOOKING_ON)
        self.assertEqual(outcome, launch.TRIGGER_LAUNCHED)
        popen.assert_not_called()
        handed = json.loads(self.trigger_file.read_text(encoding="utf-8"))
        self.assertEqual(handed["target"], HIT)
        self.assertTrue(handed["auto_select"])
        self.assertTrue(handed["confirm"])
        # Armed before the hand-over, exactly as before a cold launch.
        self.assertEqual(self.cooldown_outcome(), "LAUNCHED")

    def test_a_standby_still_filling_gets_the_hit_too(self):
        self.write_heartbeat(state=reservation.STANDBY_FILLING)
        outcome, _ = self.trigger(BOOKING_ON)
        self.assertEqual(outcome, launch.TRIGGER_LAUNCHED)
        self.assertTrue(self.trigger_file.exists())

    def test_the_confirm_gate_still_holds_for_a_hand_over(self):
        self.cooldown_file.write_text(json.dumps({
            "attempted_at": reservation.datetime.now().isoformat(), "outcome": "CANCELLED_BY_PORTAL",
        }), encoding="utf-8")
        self.write_heartbeat()
        self.trigger(BOOKING_ON)
        handed = json.loads(self.trigger_file.read_text(encoding="utf-8"))
        self.assertFalse(handed["confirm"])
        self.assertEqual(self.cooldown_outcome(), "CANCELLED_BY_PORTAL")

    def test_a_busy_or_stale_standby_is_not_handed_the_hit(self):
        for state, age in ((reservation.STANDBY_BOOKING, 0), (reservation.STANDBY_READY, 60)):
            with self.subTest(state=state, age=age):
                self.write_heartbeat(state=state, age=age)
                outcome, popen = self.trigger(BOOKING_ON)
                self.assertEqual(outcome, launch.TRIGGER_ALREADY_RUNNING)
                self.assertFalse(self.trigger_file.exists())
                self.assertIsNone(self.cooldown_outcome())

    def test_the_manual_open_browser_never_hands_over(self):
        self.write_heartbeat()
        with (
            patch.object(launch.chrome, "chrome_available", return_value=True),
            patch.object(launch, "_port_busy", return_value=True),
        ):
            outcome = launch.trigger_open_browser(Mock(), BOOKING_ON, auto_click=False)
        self.assertEqual(outcome, launch.TRIGGER_ALREADY_RUNNING)
        self.assertFalse(self.trigger_file.exists())

    def test_a_failed_hand_over_drops_the_gate_and_retries_next_poll(self):
        self.write_heartbeat()
        with patch.object(reservation, "write_trigger", side_effect=OSError("disk full")):
            outcome, _ = self.trigger(BOOKING_ON)
        self.assertEqual(outcome, launch.TRIGGER_LAUNCH_FAILED)
        self.assertIsNone(self.cooldown_outcome())

    def test_a_hand_over_not_yet_picked_up_is_not_overwritten(self):
        # The standby is still filling Krok 1 when the next poll finds a hit.
        self.write_heartbeat(state=reservation.STANDBY_FILLING)
        self.trigger(BOOKING_ON)
        first = self.trigger_file.read_text(encoding="utf-8")
        outcome, popen = self.trigger(BOOKING_ON)
        self.assertEqual(outcome, launch.TRIGGER_ALREADY_RUNNING)
        popen.assert_not_called()
        # The first hand-over keeps its confirm and the gate armed for it.
        self.assertEqual(self.trigger_file.read_text(encoding="utf-8"), first)
        self.assertTrue(json.loads(first)["confirm"])
        self.assertEqual(self.cooldown_outcome(), "LAUNCHED")

    def test_a_stale_pending_hand_over_does_not_block_a_new_one(self):
        reservation.write_trigger(HIT, True, False,
                                  now=time.time() - reservation.STANDBY_TRIGGER_MAX_AGE_SECONDS - 5)
        self.write_heartbeat()
        outcome, _ = self.trigger(BOOKING_ON)
        self.assertEqual(outcome, launch.TRIGGER_LAUNCHED)
        self.assertTrue(json.loads(self.trigger_file.read_text(encoding="utf-8"))["confirm"])


class EnsureStandbyTests(StateFiles):
    def setUp(self):
        super().setUp()
        self.session = self.dir / "session.json"
        self.session.write_text("{}", encoding="utf-8")
        for target in (
            patch.object(launch, "SESSION_FILE", self.session),
            patch.object(reservation, "SERVICE_MODE", True),
            patch.object(launch.chrome, "chrome_available", return_value=True),
            patch.object(launch, "_open_reschedule_log", return_value=None),
            patch.object(launch, "_last_launch", {"at": None}),
        ):
            target.start()
            self.addCleanup(target.stop)

    def ensure(self, config=BOOKING_ON, port_busy=False):
        with (
            patch.object(launch, "_port_busy", return_value=port_busy),
            patch.object(launch.subprocess, "Popen") as popen,
        ):
            started = launch.ensure_booking_standby(Mock(), config)
        return started, popen

    def test_starts_the_standby_browser(self):
        started, popen = self.ensure()
        self.assertTrue(started)
        cmd = popen.call_args.args[0]
        self.assertIn("--standby", cmd)
        self.assertNotIn("--confirm-reschedule", cmd)

    def test_leaves_things_alone_when_it_should(self):
        cases = {
            "disabled": dict(config={"auto_select_slot": False}),
            "booking browser open": dict(port_busy=True),
        }
        for name, kwargs in cases.items():
            with self.subTest(name):
                started, popen = self.ensure(**kwargs)
                self.assertFalse(started)
                popen.assert_not_called()

    def test_one_standby_at_a_time(self):
        self.write_heartbeat(state=reservation.STANDBY_FILLING)
        started, popen = self.ensure()
        self.assertFalse(started)
        popen.assert_not_called()

    def test_not_straight_after_a_cold_booking_launch(self):
        # The cold launch's Chrome isn't on the port yet; a standby started now
        # would open a second tab in that browser and log both out.
        with (
            patch.object(launch, "_port_busy", return_value=False),
            patch.object(launch.subprocess, "Popen"),
        ):
            outcome = launch.trigger_open_browser(Mock(), BOOKING_ON, target_hit=HIT)
        self.assertEqual(outcome, launch.TRIGGER_LAUNCHED)
        started, popen = self.ensure()
        self.assertFalse(started)
        popen.assert_not_called()
        with patch.object(launch.time, "monotonic",
                          return_value=time.monotonic() + launch.LAUNCH_SETTLE_SECONDS + 1):
            started, _ = self.ensure()
        self.assertTrue(started)

    def test_needs_a_session(self):
        self.session.unlink()
        started, popen = self.ensure()
        self.assertFalse(started)
        popen.assert_not_called()


class LogoutFlagTests(unittest.TestCase):
    def test_the_booking_tab_drops_the_portals_logout_flag_on_every_load(self):
        with (
            patch.object(reservation, "find_chrome", return_value="chrome"),
            patch.object(reservation, "ensure_private_profile_dir"),
            patch.object(reservation.subprocess, "Popen"),
            patch.object(reservation.cdp_client, "wait_for_debug_port"),
            patch.object(reservation.cdp_client, "set_cookies"),
            patch.object(reservation.cdp_client, "create_page_target", return_value="tab"),
            patch.object(reservation.cdp_client, "navigate_target") as navigate,
            patch.object(reservation.cdp_client, "bring_target_to_front"),
        ):
            reservation.launch_logged_in_chrome(9555, reservation.DEFAULT_URL, {})
        script = navigate.call_args.kwargs["script"]
        self.assertIn("removeItem", script)
        self.assertIn(json.dumps(reservation.LOGOUT_FLAG_KEY), script)


class KeepStandbyFromLoopTests(unittest.TestCase):
    def test_only_after_a_poll_that_reached_the_portal(self):
        for status, expected in (
            ({"outcome": "no_slot"}, True),
            ({"outcome": "slot_found"}, True),
            ({"outcome": "auth_expired"}, False),
            ({"outcome": "network_error"}, False),
            ({"outcome": "no_slot", "paused": True}, False),
        ):
            with self.subTest(status=status), \
                    patch.object(notifier, "load_object", return_value=BOOKING_ON), \
                    patch.object(launch, "ensure_booking_standby") as ensure:
                notifier.keep_booking_standby(Mock(), status)
                self.assertEqual(ensure.called, expected)

    def test_a_failure_never_breaks_the_poll_loop(self):
        logger = Mock()
        with patch.object(notifier, "load_object", return_value=BOOKING_ON), \
                patch.object(launch, "ensure_booking_standby", side_effect=RuntimeError("boom")):
            notifier.keep_booking_standby(logger, {"outcome": "no_slot"})
        logger.exception.assert_called_once()


class StandbyHandleTests(StateFiles):
    def browser(self, filled=43):
        beat = Mock(state=reservation.STANDBY_READY)
        with patch.object(reservation, "read_config", return_value=BOOKING_ON):
            standby = reservation.StandbyBrowser("127.0.0.1", 9555, reservation.DEFAULT_URL, "tab", beat, {})
        standby.filled = filled
        return standby

    def hand_over(self, confirm=True, age=0.0):
        if confirm:
            reservation.record_confirm_cooldown("LAUNCHED")
        return {"target": HIT, "auto_select": True, "confirm": confirm, "written_at": time.time() - age}

    def handle(self, standby, trigger, ready=True, submit=True, select=reservation.SELECT_SUBMITTED,
               config=BOOKING_ON):
        with (
            patch.object(reservation, "read_config", return_value=config),
            patch.object(standby, "sync_cookies") as sync,
            patch.object(standby, "page_ready", return_value=ready),
            patch.object(standby, "reload_and_fill", return_value=True) as refill,
            patch.object(reservation, "submit_step1", return_value=submit) as submit_step1,
            patch.object(reservation, "try_select_target_slot", return_value=select) as select_slot,
            patch.object(reservation.cdp_client, "bring_target_to_front"),
        ):
            outcome = standby.handle(trigger)
        self.synced = sync.called
        return outcome, refill, submit_step1, select_slot

    def test_a_prefilled_page_goes_straight_to_the_submit(self):
        outcome, refill, submit_step1, select_slot = self.handle(self.browser(), self.hand_over())
        self.assertTrue(self.synced)  # the hit's own poll has just rotated the session
        refill.assert_not_called()
        submit_step1.assert_called_once()
        self.assertTrue(select_slot.call_args.kwargs["confirm"])
        self.assertEqual(outcome, reservation._STANDBY_HOLD)

    def test_a_page_that_lost_its_fill_is_filled_again_first(self):
        _, refill, submit_step1, _ = self.handle(self.browser(), self.hand_over(), ready=False)
        refill.assert_called_once()
        submit_step1.assert_called_once()

    def test_a_hit_at_another_centre_is_filled_for_that_centre(self):
        _, refill, _, _ = self.handle(self.browser(filled=7), self.hand_over())
        self.assertEqual(refill.call_args.args, (HIT["word"], 43))

    def test_a_form_filled_for_another_pkk_or_category_is_filled_again_first(self):
        for change in ({"profile_number": "2"}, {"category": 6}):
            with self.subTest(change=change):
                _, refill, submit_step1, _ = self.handle(
                    self.browser(), self.hand_over(), config={**BOOKING_ON, **change})
                refill.assert_called_once()
                submit_step1.assert_called_once()

    def test_a_pkk_changed_in_settings_drops_the_waiting_fill(self):
        for config, filled in ((BOOKING_ON, 43), ({**BOOKING_ON, "profile_number": "2"}, None)):
            with self.subTest(config=config):
                standby = self.browser()
                standby.filled_at = time.monotonic()
                with (
                    patch.object(reservation, "SERVICE_MODE", True),
                    patch.object(reservation, "read_config", return_value=config),
                    patch.object(reservation.cdp_client, "browser_ws_url"),
                    patch.object(standby, "sync_cookies"),
                    patch.object(standby, "page_ready", return_value=True),
                ):
                    self.assertTrue(standby.healthy())
                self.assertEqual(standby.filled, filled)

    def test_nothing_submitted_means_back_to_waiting_at_once(self):
        outcome, *_ = self.handle(self.browser(), self.hand_over(), select=reservation.SELECT_ABANDONED)
        self.assertEqual(outcome, reservation._STANDBY_REFILL)

    def test_a_slot_left_on_the_summary_is_left_alone_for_a_while(self):
        outcome, *_ = self.handle(self.browser(), self.hand_over(confirm=False),
                                  select=reservation.SELECT_ON_SUMMARY)
        self.assertEqual(outcome, reservation._STANDBY_HOLD)

    def test_a_reservation_the_portal_cancelled_leaves_nothing_to_wait_for(self):
        outcome, *_ = self.handle(self.browser(), self.hand_over(), select=reservation.SELECT_CANCELLED)
        self.assertEqual(outcome, reservation._STANDBY_REFILL)

    def test_a_hit_found_while_the_tab_is_held_is_dropped_with_its_gate(self):
        standby = self.browser()
        sleeps = []

        def sleep(seconds):
            sleeps.append(seconds)
            reservation.write_trigger(HIT, True, True)
            reservation.record_confirm_cooldown("LAUNCHED")

        standby.hold(seconds=300, sleep=sleep)
        self.assertEqual(sleeps, [300])
        self.assertFalse(self.trigger_file.exists())
        self.assertIsNone(self.cooldown_outcome())
        self.assertEqual(standby.beat.set.call_args_list[0].args[0], reservation.STANDBY_BOOKING)
        self.assertEqual(standby.beat.set.call_args.args[0], reservation.STANDBY_FILLING)

    def test_the_heartbeat_stays_busy_from_the_attempt_into_the_hold(self):
        standby = self.browser()
        states = []

        def set_state(state, *args):
            states.append(state)
            standby.beat.state = state

        standby.beat.set.side_effect = set_state
        with (
            patch.object(reservation, "take_trigger", side_effect=[self.hand_over(), StopIteration]),
            patch.object(standby, "sync_cookies"),
            patch.object(standby, "page_ready", return_value=True),
            patch.object(reservation, "submit_step1", return_value=True),
            patch.object(reservation, "try_select_target_slot",
                         return_value=reservation.SELECT_ON_SUMMARY),
            patch.object(reservation.cdp_client, "bring_target_to_front"),
            patch.object(standby, "hold", side_effect=lambda: states.append("hold")),
        ):
            with self.assertRaises(StopIteration):
                standby.run()
        # Nothing in between would accept a hit that hold() then drops.
        self.assertEqual(states, [reservation.STANDBY_BOOKING, "hold"])

    def test_giving_up_before_the_slot_step_drops_the_gate(self):
        outcome, _, _, select_slot = self.handle(self.browser(), self.hand_over(), submit=False)
        select_slot.assert_not_called()
        self.assertEqual(outcome, reservation._STANDBY_REFILL)
        self.assertIsNone(self.cooldown_outcome())

    def test_a_stale_hand_over_is_dropped_with_its_gate(self):
        trigger = self.hand_over(age=reservation.STANDBY_TRIGGER_MAX_AGE_SECONDS + 5)
        outcome, refill, submit_step1, _ = self.handle(self.browser(), trigger)
        submit_step1.assert_not_called()
        refill.assert_not_called()
        self.assertEqual(outcome, reservation._STANDBY_REFILL)
        self.assertIsNone(self.cooldown_outcome())

    def test_the_rotated_session_reaches_the_browser_without_a_reload(self):
        standby = self.browser()
        name = sorted(reservation.cdp_client.COOKIE_NAMES)[0]
        fresh = {cookie: "old" for cookie in reservation.cdp_client.COOKIE_NAMES}
        fresh[name] = "new"
        with (
            patch.object(reservation, "load_session_cookies", return_value=fresh),
            patch.object(reservation.cdp_client, "set_cookies") as set_cookies,
        ):
            standby.sync_cookies()
            standby.sync_cookies()  # unchanged since: nothing to send
        set_cookies.assert_called_once()
        self.assertEqual(set_cookies.call_args.args[2][name], "new")
        self.assertEqual(standby.filled, 43)

    def test_a_session_mid_relogin_is_left_alone(self):
        standby = self.browser()
        with (
            patch.object(reservation, "load_session_cookies", side_effect=SystemExit("no session")),
            patch.object(reservation.cdp_client, "set_cookies") as set_cookies,
        ):
            standby.sync_cookies()
        set_cookies.assert_not_called()
        self.assertEqual(standby.filled, 43)

    def test_after_the_hand_off_the_slot_step_owns_the_gate(self):
        # try_select_target_slot releases or keeps the gate itself; a crash
        # inside it leaves the gate armed and the tab untouched.
        standby = self.browser()
        trigger = self.hand_over()
        with (
            patch.object(standby, "sync_cookies"),
            patch.object(standby, "page_ready", return_value=True),
            patch.object(reservation, "submit_step1", return_value=True),
            patch.object(reservation, "try_select_target_slot", side_effect=RuntimeError("socket")),
            patch.object(reservation.cdp_client, "bring_target_to_front"),
        ):
            outcome = standby.handle(trigger)
        self.assertEqual(outcome, reservation._STANDBY_HOLD)
        self.assertEqual(self.cooldown_outcome(), "LAUNCHED")


if __name__ == "__main__":
    unittest.main()
