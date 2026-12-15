"""A created reservation is read back before it is reported (2026-12-15:
the portal cancelled one seconds after Reservations/create answered 200)."""

import json
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from info_kierowca_notifier.booking import reservation as r

CANCELLED = {"status": "Cancelled", "statusEnum": 8,
             "cancellationReason": "Brak miejsc na wybranym egzaminie"}
PENDING = {"status": "WaitingForPayment", "statusEnum": 1, "cancellationReason": ""}


class ReservationStateTests(unittest.TestCase):
    def test_state_from_status_fields(self):
        self.assertEqual(r.reservation_state(CANCELLED), r.RESERVATION_CANCELLED)
        self.assertEqual(r.reservation_state({"status": "Anulowana"}), r.RESERVATION_CANCELLED)
        self.assertEqual(r.reservation_state({"status": "", "cancellationReason": "x"}), r.RESERVATION_CANCELLED)
        self.assertEqual(r.reservation_state(PENDING), r.RESERVATION_ACTIVE)
        self.assertIsNone(r.reservation_state({}))
        self.assertIsNone(r.reservation_state(None))

    def test_status_fields_keep_no_personal_data(self):
        payload = dict(CANCELLED, id=258482968241594368, pesel="secret", firstName="secret")
        fields = r.reservation_status_fields(payload)
        self.assertEqual(set(fields), {"status", "statusEnum", "cancellationReason"})
        self.assertEqual(r.reservation_id_from_payload(payload), "258482968241594368")
        self.assertIsNone(r.reservation_id_from_payload({"id": "../x"}))

    def test_late_cancellation_is_caught(self):
        reads = iter([PENDING, PENDING, CANCELLED])
        sleeps = []
        state, reason = r.confirm_reservation_state(
            "1", PENDING, fetch=lambda _id: next(reads), sleep=sleeps.append, delays=(1, 2, 3, 4))
        self.assertEqual(state, r.RESERVATION_CANCELLED)
        self.assertIn("Brak miejsc", reason)
        self.assertEqual(sleeps, [1, 2, 3])

    def test_cancelled_in_the_create_response_needs_no_wait(self):
        fetch = mock.Mock()
        state, _ = r.confirm_reservation_state("1", CANCELLED, fetch=fetch, sleep=mock.Mock())
        self.assertEqual(state, r.RESERVATION_CANCELLED)
        fetch.assert_not_called()

    def test_active_after_all_reads(self):
        state, _ = r.confirm_reservation_state(
            "1", None, fetch=lambda _id: PENDING, sleep=lambda _s: None, delays=(1, 1))
        self.assertEqual(state, r.RESERVATION_ACTIVE)

    def test_unreadable_is_unverified(self):
        state, _ = r.confirm_reservation_state(
            "1", None, fetch=lambda _id: None, sleep=lambda _s: None, delays=(1,))
        self.assertEqual(state, r.RESERVATION_UNVERIFIED)
        state, _ = r.confirm_reservation_state(None, None, fetch=mock.Mock(), sleep=mock.Mock())
        self.assertEqual(state, r.RESERVATION_UNVERIFIED)

    def test_fetch_reads_only_from_info_kierowca(self):
        with tempfile.TemporaryDirectory() as d:
            session = Path(d) / "session.json"
            session.write_text(json.dumps({"cookies": []}), encoding="utf-8")
            calls = []

            def request(url, sess):
                calls.append(url)
                return 200, json.dumps(dict(CANCELLED, id=5, pesel="x")).encode(), {}

            fields = r.fetch_reservation_status("5", request=request, session_file=session)
            self.assertEqual(r.reservation_state(fields), r.RESERVATION_CANCELLED)
            self.assertTrue(calls[0].startswith("https://info-kierowca.pl/bknd/exam/api/v1/Reservations/5"))
            self.assertIsNone(r.fetch_reservation_status(
                "5", request=lambda *_: (401, b"", {}), session_file=session))
            self.assertIsNone(r.fetch_reservation_status(
                "5", request=mock.Mock(side_effect=OSError), session_file=session))

    def test_reminder_skipped_when_cancelled_meanwhile(self):
        now = datetime(2026, 12, 15, 7, 40)
        with mock.patch.object(r, "push_ntfy") as push:
            sent = r.remind_before_deadline("t", now + timedelta(minutes=30), "Egzamin", "17/12/2026", "14:00",
                                            sleep=lambda _s: None, now=lambda: now, still_active=lambda: False)
        self.assertFalse(sent)
        push.assert_not_called()

    def test_messages(self):
        title, body = r.reservation_cancelled_message("Egzamin", "17/12/2026", "14:00", "PORD Gdańsk", "Brak miejsc")
        self.assertIn("cancelled", title)
        self.assertIn("Nothing to pay", body)
        _t, body = r.reservation_created_message("Egzamin", "17/12/2026", "14:00", "PORD Gdańsk",
                                                 datetime(2026, 12, 15, 8, 9), "assumed",
                                                 datetime(2026, 12, 15, 7, 40), status_verified=False)
        self.assertIn("could not be read back", body)


if __name__ == "__main__":
    unittest.main()
