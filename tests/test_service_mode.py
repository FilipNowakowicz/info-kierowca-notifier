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

    def test_hidden_toggle_does_not_block_the_manual_button(self):
        # Settings hides auto_open_browser here, so it could not be turned on.
        with (
            patch.object(launch, "SERVICE_MODE", True),
            patch.object(launch.chrome, "chrome_available", return_value=False),
        ):
            outcome = launch.trigger_open_browser(
                Mock(), {"auto_open_browser": False}, auto_click=False
            )
        self.assertEqual(outcome, launch.TRIGGER_NO_BROWSER)

    def test_pages_hide_what_the_container_cannot_do(self):
        pages = {
            "dashboard": (lambda: app.for_service_mode(app.DASHBOARD_PAGE), 'id="ikw-quit-btn"'),
            "login": (lambda: app.for_service_mode(app.LOGIN_PAGE), 'class="methods"'),
            "settings": (lambda: app.render_wizard().decode(), 'id="booking-controls"'),
        }
        for name, (render, hidden_element) in pages.items():
            with self.subTest(page=name):
                native = render()
                self.assertIn(hidden_element, native)
                self.assertNotIn(app.SERVICE_MODE_HTML, native)
                with patch.object(app, "SERVICE_MODE", True):
                    self.assertEqual(render().count(app.SERVICE_MODE_HTML), 1)

    def test_settings_offer_only_mobywatel(self):
        existing = {"login_method": "profil_zaufany", "ntfy_topic": "topic"}
        self.assertIn(app.PZ_OPTION, app.render_wizard(existing).decode())
        with patch.object(app, "SERVICE_MODE", True):
            page = app.render_wizard(existing).decode()
        self.assertNotIn(app.PZ_OPTION, page)
        self.assertIn('"login_method": "mobywatel"', page)


if __name__ == "__main__":
    unittest.main()
