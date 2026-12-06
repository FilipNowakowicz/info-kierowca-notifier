import io
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

from info_kierowca_notifier import console
from info_kierowca_notifier.auth import diagnostics, session


class AuthDiagnosticsTests(unittest.TestCase):
    def test_owned_redirected_stdout_and_stderr_use_utf8(self):
        polish = "ą, ć, ę, ł, ń, ó, ś, ź, ż"
        stdout, stderr = io.BytesIO(), io.BytesIO()
        with (
            io.TextIOWrapper(stdout, encoding="cp1251", errors="strict") as out,
            io.TextIOWrapper(stderr, encoding="cp1251", errors="strict") as err,
            redirect_stdout(out),
            redirect_stderr(err),
        ):
            console.configure_output(utf8=True)
            diagnostics.log(polish)
            print(polish, file=err)
            self.assertEqual(stdout.getvalue().decode("utf-8").splitlines(), [polish])
            self.assertEqual(stderr.getvalue().decode("utf-8").splitlines(), [polish])

    def test_broken_stdout_falls_back_to_redirected_stderr(self):
        stdout = Mock(spec=io.TextIOBase)
        stdout.encoding = "utf-8"
        stdout.write.side_effect = BrokenPipeError
        stderr = io.BytesIO()
        with (
            io.TextIOWrapper(stderr, encoding="cp1251", errors="strict") as err,
            redirect_stdout(stdout),
            redirect_stderr(err),
        ):
            diagnostics.log("Zaloguj się")
            self.assertEqual(stderr.getvalue().decode("cp1251").splitlines(), [r"Zaloguj si\u0119"])

    def test_missing_stdout_does_not_prevent_configuring_stderr(self):
        with (
            io.TextIOWrapper(io.BytesIO(), encoding="cp1251") as err,
            redirect_stdout(None),
            redirect_stderr(err),
        ):
            console.configure_output(utf8=True)
            self.assertEqual(err.encoding, "utf-8")

    def test_windowed_cookie_wait_keeps_click_diagnostics_in_utf8_log(self):
        browser = Mock()
        browser.poll.return_value = None
        cookies = dict.fromkeys(session.cdp_client.COOKIE_NAMES, "synthetic-cookie-value")
        click = {
            "clicked": True, "requested_label": session.AUTO_CLICK_TARGETS[0],
            "matched_text": "ą, ć, ę, ł, ń, ó, ś, ź, ż", "page_host": "login.gov.pl",
            "tag": "BUTTON", "element_id": "chooser", "element_class": "tile", "href": "",
        }
        with tempfile.TemporaryDirectory() as directory:
            log_file = Path(directory) / "auto-refresh.log"
            with (
                redirect_stdout(None),
                redirect_stderr(None),
                patch.object(diagnostics, "AUTO_REFRESH_LOG_FILE", log_file),
                patch.object(diagnostics, "ensure_state_dir"),
                patch.object(session.cdp_client, "evaluate_in_page", return_value=click),
                patch.object(session.cdp_client, "fetch_cookies"),
                patch.object(session.cdp_client, "extract_info_kierowca_cookies", side_effect=[{}, cookies]),
                patch.object(session, "remove_observer_script") as remove_observer,
                patch.object(session.time, "sleep"),
            ):
                result = session.wait_for_cookies(
                    "127.0.0.1", 9333, 5, browser, target="tab", observer_identifier="observer",
                )
            self.assertEqual(result, cookies)
            remove_observer.assert_called_once_with("127.0.0.1", 9333, "tab", "observer")
            output = log_file.read_text(encoding="utf-8")
            self.assertIn("matched='ą, ć, ę, ł, ń, ó, ś, ź, ż'", output)
            self.assertNotIn("synthetic-cookie-value", output)

    def test_unavailable_streams_and_file_do_not_raise(self):
        with (
            redirect_stdout(None),
            redirect_stderr(None),
            patch.object(diagnostics, "ensure_state_dir"),
            patch.object(diagnostics, "open_log", side_effect=PermissionError) as open_log,
        ):
            diagnostics.log("Zaloguj się")
        open_log.assert_called_once()
