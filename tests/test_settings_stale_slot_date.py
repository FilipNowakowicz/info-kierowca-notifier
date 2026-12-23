"""A Settings page opened before a booking must not write the old exam date back."""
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


class StaleSlotDateTests(unittest.TestCase):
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

    BOOKED = {**FORM, "current_slot_date": "2027-03-10"}

    def test_a_date_left_as_loaded_keeps_the_newly_booked_one(self):
        form = {**FORM, "loaded_current_slot_date": "2027-05-01", "phone_alerts": False}
        saved = self.save(self.BOOKED, form)
        self.assertEqual(saved["current_slot_date"], "2027-03-10")
        self.assertFalse(saved["phone_alerts"])

    def test_a_date_the_user_changed_wins(self):
        form = {**FORM, "current_slot_date": "2027-04-01", "loaded_current_slot_date": "2027-05-01"}
        self.assertEqual(self.save(self.BOOKED, form)["current_slot_date"], "2027-04-01")

    def test_the_form_sends_the_date_it_was_loaded_with(self):
        self.assertIn("loaded_current_slot_date: EXISTING_CONFIG", app.WIZARD_PAGE)


if __name__ == "__main__":
    unittest.main()
