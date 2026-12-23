"""Saving Settings must not drop booking_standby, which only config.json can set."""
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from info_kierowca_notifier import app, notifier

FORM = {
    "profile_number": "1", "ntfy_topic": "topic", "organization_ids": [43], "category": 5,
    "exam_types": ["Practice"], "current_slot_date": "2027-05-01",
}


class KeepBookingStandbyTests(unittest.TestCase):
    def save(self, on_disk, form):
        """Post `form` to /setup over `on_disk`; return the config written."""
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "config.json"
            config.write_text(json.dumps(on_disk), encoding="utf-8")
            handler = app.AppHandler.__new__(app.AppHandler)
            handler._read_json_body = lambda: dict(form)
            handler._send_json = Mock()
            with (
                patch.object(notifier, "CONFIG_FILE", config),
                patch.object(notifier, "SESSION_FILE", Path(tmp) / "session.json"),
                patch.object(app.AppHandler, "logger", Mock()),
                patch.object(app.AppHandler, "dash_status", {}),
                patch.object(app.AppHandler, "wake_event", threading.Event()),
            ):
                handler._handle_setup()
            self.assertEqual(handler._send_json.call_args.args[0], 200)
            return json.loads(config.read_text(encoding="utf-8"))

    def test_a_hand_set_booking_standby_survives_a_settings_save(self):
        for value in (False, True):
            with self.subTest(value=value):
                saved = self.save({**FORM, "booking_standby": value}, FORM)
                self.assertIs(saved.get("booking_standby"), value)

    def test_it_is_not_added_when_it_was_never_set(self):
        self.assertNotIn("booking_standby", self.save(FORM, FORM))


if __name__ == "__main__":
    unittest.main()
