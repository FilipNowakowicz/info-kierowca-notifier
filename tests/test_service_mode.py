import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, patch

from info_kierowca_notifier import app
from info_kierowca_notifier.booking import launch


class ServiceModeTests(unittest.TestCase):
    def test_automatic_booking_runs_in_the_container_when_enabled(self):
        config = {
            "auto_open_browser": True,
            "auto_select_slot": True,
            "auto_confirm_reschedule": True,
        }
        with (
            patch.object(launch, "SERVICE_MODE", True),
            patch.object(launch.chrome, "chrome_available", return_value=False) as browser,
        ):
            outcome = launch.trigger_open_browser(Mock(), config)
        self.assertEqual(outcome, launch.TRIGGER_NO_BROWSER)
        browser.assert_called_once()

    def test_automatic_booking_still_follows_auto_open_browser_in_the_container(self):
        with (
            patch.object(launch, "SERVICE_MODE", True),
            patch.object(launch.chrome, "chrome_available") as browser,
        ):
            outcome = launch.trigger_open_browser(Mock(), {"auto_open_browser": False})
        self.assertEqual(outcome, launch.TRIGGER_DISABLED)
        browser.assert_not_called()

    def test_booking_controls_are_shown_in_the_container(self):
        self.assertNotIn("#booking-controls", app.SERVICE_MODE_HTML)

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
            "settings": (lambda: app.render_wizard().decode(), app.PZ_OPTION),
        }
        for name, (render, hidden_element) in pages.items():
            with self.subTest(page=name):
                native = render()
                self.assertIn(hidden_element, native)
                self.assertNotIn(app.SERVICE_MODE_HTML, native)
                with patch.object(app, "SERVICE_MODE", True):
                    self.assertEqual(render().count(app.SERVICE_MODE_HTML), 1)

    def test_only_mobywatel_is_offered_and_accepted(self):
        self.assertIn(app.PZ_OPTION, app.render_wizard().decode())
        self.assertIn("profil_zaufany", app.supported_login_methods())
        with patch.object(app, "SERVICE_MODE", True):
            self.assertNotIn(app.PZ_OPTION, app.render_wizard().decode())
            self.assertEqual(app.supported_login_methods(), ("mobywatel",))

    def test_copied_profil_zaufany_config_is_switched_to_mobywatel(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text(json.dumps({"login_method": "profil_zaufany", "ntfy_topic": "t"}))
            with (
                patch.object(app, "SERVICE_MODE", True),
                patch.object(app.notifier, "CONFIG_FILE", path),
            ):
                app.drop_unsupported_login_method(Mock())
            self.assertEqual(
                json.loads(path.read_text()), {"login_method": "mobywatel", "ntfy_topic": "t"}
            )

    def test_dashboard_times_carry_their_utc_offset(self):
        # The browser may be in another time zone than the server.
        status = {}
        with patch.object(app.notifier, "save_status"):
            app.notifier.update_status(status, "no_slot", "", [])
        self.assertIsNotNone(datetime.fromisoformat(status["last_check"]).tzinfo)


if __name__ == "__main__":
    unittest.main()
