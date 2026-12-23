import io
import json
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from unittest import mock

from info_kierowca_notifier.booking import reservation

NOW = datetime(2026, 12, 10, 14, 5)
TARGET = json.dumps({
    "word": "WORD Łódź", "exam_type": "Theoretical",
    "datetime": "2026-12-12T10:00:00", "organization_id": 43,
})


class DeadlineFromApiTests(unittest.TestCase):
    def test_a_nested_payment_key_is_found(self):
        payload = {"id": 7, "reservation": {"paymentDeadline": "2026-12-10T14:35:00"}}
        self.assertEqual(reservation.deadline_from_payload(payload, NOW), datetime(2026, 12, 10, 14, 35))

    def test_utc_and_long_fractions_are_read_as_local_time(self):
        local = NOW + timedelta(minutes=30)
        utc = local.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S") + ".1234567Z"
        found = reservation.deadline_from_payload({"expirationDate": utc}, NOW)
        self.assertEqual(found, local + timedelta(microseconds=123456))

    def test_dates_that_are_not_a_payment_window_are_ignored(self):
        payload = {
            "validFrom": "2026-12-01T00:00:00",       # past
            "examDate": "2026-12-12T10:00:00",        # key is not a deadline
            "paymentDue": "2027-01-10T10:00:00",      # a month out
        }
        self.assertIsNone(reservation.deadline_from_payload(payload, NOW))

    def test_result_keeps_key_names_but_no_values(self):
        body = json.dumps({"pesel": "90010112345", "payment": {"deadline": "2026-12-10T14:35:00"}})
        result = reservation.ReservationCreateObserver._make_result({"status": 200}, body)
        self.assertEqual(result["response_keys"], ["pesel", "payment", "payment.deadline"])
        self.assertNotIn("90010112345", json.dumps(result))
        self.assertTrue(result["ok"])


class DeadlineFromPageTests(unittest.TestCase):
    def test_full_date_and_time(self):
        found = reservation.deadline_from_page_text(["Opłać rezerwację do 10.12.2026 godz. 14:35."], NOW)
        self.assertEqual(found, datetime(2026, 12, 10, 14, 35))

    def test_minutes(self):
        found = reservation.deadline_from_page_text(["Płatność należy wykonać w ciągu 30 minut"], NOW)
        self.assertEqual(found, NOW + timedelta(minutes=30))

    def test_clock_time_only(self):
        found = reservation.deadline_from_page_text(["Opłać do godz. 14:35"], NOW)
        self.assertEqual(found, datetime(2026, 12, 10, 14, 35))

    def test_nothing_usable(self):
        self.assertIsNone(reservation.deadline_from_page_text(["Opłata 50 zł"], NOW))
        self.assertIsNone(reservation.deadline_from_page_text([], NOW))


class ResolveDeadlineTests(unittest.TestCase):
    def test_api_beats_page_beats_assumption(self):
        api = {"payment_deadline": "2026-12-10T14:30:00"}
        page = ["Opłać w ciągu 20 minut"]
        self.assertEqual(reservation.resolve_payment_deadline(api, page, NOW),
                         (datetime(2026, 12, 10, 14, 30), "portal_api"))
        self.assertEqual(reservation.resolve_payment_deadline({}, page, NOW),
                         (NOW + timedelta(minutes=20), "portal_page"))
        self.assertEqual(reservation.resolve_payment_deadline(None, [], NOW),
                         (NOW + timedelta(minutes=30), "assumed"))

    def test_message_names_the_deadline_and_time_left(self):
        title, body = reservation.reservation_created_message(
            "Egzamin teoretyczny", "12/12/2026", "10:00", "WORD Łódź",
            NOW + timedelta(minutes=30), "assumed", NOW,
        )
        self.assertIn("pay by 14:35", title)
        self.assertIn("30 min left", body)
        self.assertIn("WORD Łódź", body)
        self.assertIn("assumed", body)


class ReminderTests(unittest.TestCase):
    def test_reminder_fires_ten_minutes_before(self):
        sleep = mock.Mock()
        with mock.patch.object(reservation, "push_ntfy") as push, redirect_stdout(io.StringIO()):
            sent = reservation.remind_before_deadline(
                "t", NOW + timedelta(minutes=30), "Egzamin", "12/12/2026", "10:00",
                sleep=sleep, now=lambda: NOW,
            )
        self.assertTrue(sent)
        sleep.assert_called_once_with(20 * 60)
        self.assertEqual(push.call_args.kwargs["click"], reservation.PAYMENT_URL)

    def test_no_reminder_when_it_is_already_too_late(self):
        sleep = mock.Mock()
        with mock.patch.object(reservation, "push_ntfy") as push:
            sent = reservation.remind_before_deadline(
                "t", NOW + timedelta(minutes=5), "Egzamin", "12/12/2026", "10:00",
                sleep=sleep, now=lambda: NOW,
            )
        self.assertFalse(sent)
        sleep.assert_not_called()
        push.assert_not_called()


class CreateOutcomeTests(unittest.TestCase):
    def run_flow(self, api_result, page_status):
        observer = mock.Mock()
        observer.start.return_value = observer
        observer.wait.return_value = api_result
        patches = [
            mock.patch.object(reservation, "wait_and_expand_date", return_value=True),
            mock.patch.object(reservation, "wait_and_select_slot", return_value=True),
            mock.patch.object(reservation, "wait_and_click_enabled", return_value=True),
            mock.patch.object(reservation, "wait_for_page_text", return_value=True),
            mock.patch.object(reservation, "wait_and_click_radio_selector", return_value=True),
            mock.patch.object(reservation, "summary_matches_target", return_value=True),
            mock.patch.object(reservation, "target_beats_current_slot", return_value=True),
            mock.patch.object(reservation, "record_confirm_cooldown", return_value=True),
            mock.patch.object(reservation, "reset_confirm_marker"),
            mock.patch.object(reservation, "ReservationCreateObserver", return_value=observer),
            mock.patch.object(reservation, "click_confirm_once", return_value=reservation.CONFIRM_CLICKED),
            mock.patch.object(reservation, "observe_post_create",
                              return_value={"status": page_status, "message": ""}),
            mock.patch.object(reservation, "read_payment_text", return_value=[]),
            mock.patch.object(reservation, "read_config", return_value={"ntfy_topic": "t"}),
        ]
        self.push = mock.Mock()
        self.update = mock.Mock()
        self.remind = mock.Mock()
        patches += [
            mock.patch.object(reservation, "push_ntfy", self.push),
            mock.patch.object(reservation, "update_current_slot_date", self.update),
            mock.patch.object(reservation, "remind_before_deadline", self.remind),
            mock.patch.object(reservation, "turn_off_auto_confirm", return_value=True),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        with redirect_stdout(io.StringIO()):
            reservation.try_select_target_slot("127.0.0.1", 9555, TARGET, confirm=True)

    def test_created_reservation_pushes_deadline_and_moves_the_current_date(self):
        self.run_flow({"status": 200, "ok": True}, "step5_reached")
        self.update.assert_called_once_with("2026-12-12")
        title = self.push.call_args.args[1]
        self.assertIn("RESERVED", title)
        self.assertEqual(self.push.call_args.kwargs["click"], reservation.PAYMENT_URL)
        self.remind.assert_called_once()

    def test_api_success_without_step5_still_counts(self):
        self.run_flow({"status": 200, "ok": True}, "unknown")
        self.update.assert_called_once_with("2026-12-12")
        self.assertIn("confirmation screen was not seen", self.push.call_args.args[2])

    def test_rejected_reservation_changes_nothing(self):
        self.run_flow({"status": 400, "ok": False, "message": "Termin zajęty"}, "portal_message")
        self.update.assert_not_called()
        self.remind.assert_not_called()
        self.assertIn("rejected", self.push.call_args.args[1])

    def test_unverified_click_changes_nothing(self):
        self.run_flow(None, "unknown")
        self.update.assert_not_called()
        self.remind.assert_not_called()


class PaymentPushTests(unittest.TestCase):
    def test_the_payment_push_opens_the_bookings_page(self):
        from info_kierowca_notifier import ntfy_transport

        class Response:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

        with mock.patch.object(ntfy_transport.tls_transport, "urlopen", return_value=Response()) as opened:
            reservation.push_ntfy("topic", "RESERVED", "pay", priority="urgent", click=reservation.PAYMENT_URL)
        request = opened.call_args[0][0]
        self.assertEqual(request.get_header("Click"), reservation.PAYMENT_URL)
        self.assertEqual(request.get_header("Priority"), "urgent")

if __name__ == "__main__":
    unittest.main()
