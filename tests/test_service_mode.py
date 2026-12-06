import unittest
from unittest.mock import Mock, patch

from info_kierowca_notifier import app
from info_kierowca_notifier.booking import launch


class ServiceModeTests(unittest.TestCase):
    def test_automatic_booking_is_disabled_even_with_an_existing_config(self):
        config = {
            "auto_open_browser": True,
            "auto_select_slot": True,
            "auto_confirm_reschedule": True,
        }
        with (
            patch.object(launch, "SERVICE_MODE", True),
            patch.object(launch.chrome, "chrome_available") as browser,
        ):
            self.assertEqual(launch.trigger_open_browser(Mock(), config), launch.TRIGGER_DISABLED)
        browser.assert_not_called()

    def test_manual_open_browser_stays_available(self):
        with (
            patch.object(launch, "SERVICE_MODE", True),
            patch.object(launch.chrome, "chrome_available", return_value=False),
        ):
            outcome = launch.trigger_open_browser(Mock(), {}, auto_click=False)
        self.assertNotEqual(outcome, launch.TRIGGER_DISABLED)

    def test_settings_hide_booking_automation_in_the_container(self):
        with patch.object(app, "SERVICE_MODE", True):
            page = app.render_wizard().decode()
        self.assertIn("#booking-controls{display:none}", page)
        self.assertNotIn("#booking-controls{display:none}", app.render_wizard().decode())


if __name__ == "__main__":
    unittest.main()
