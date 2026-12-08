"""The app must start, or say why not: unusable folders (#122), a taken port
and damaged state files."""
import json
import logging
import os
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

from info_kierowca_notifier import app, fileio, notifier

LOGGER = logging.getLogger("test.startup_failures")
WINDOWS = os.name == "nt"
EVERYONE = "*S-1-1-0"
USERS = "*S-1-5-32-545"

# main() itself, without touching a browser, the desktop or a running instance.
RUN_APP = """
from unittest import mock
from info_kierowca_notifier import app, notifier
app.already_running = lambda: False
notifier.notify = lambda *args: None
app.webbrowser = mock.Mock()
notifier.loop = lambda *args: None
app.ThreadingServer = mock.Mock(side_effect=SystemExit("REACHED_SERVER"))
app.main()
"""


def icacls(path, *args):
    return subprocess.run(
        ["icacls", str(path), *args], check=True, capture_output=True, text=True, errors="replace"
    ).stdout


class UnusableFolderTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name)
        self.config = self.home / ".config" / "info-kierowca-notifier"
        self.state = self.home / ".local" / "state" / "info-kierowca-notifier"
        self.config.mkdir(parents=True)
        self.state.mkdir(parents=True)

    def run_app(self):
        env = {**os.environ, "HOME": str(self.home), "USERPROFILE": str(self.home), "PYTHONUTF8": "1"}
        env.pop("INFO_KIEROWCA_SERVICE", None)
        return subprocess.run(
            [sys.executable, "-c", RUN_APP], env=env, capture_output=True,
            text=True, encoding="utf-8", errors="replace", timeout=60,
        )

    def test_usable_folders_reach_the_server(self):
        self.assertIn("REACHED_SERVER", self.run_app().stderr)
        self.assertEqual(list(self.config.iterdir()), [])

    @unittest.skipUnless(WINDOWS, "a POSIX owner's folder is simply chmod'ed back")
    def test_a_locked_folder_is_named_instead_of_a_traceback(self):
        for folder in (self.config, self.state):
            with self.subTest(folder=folder.parent.name):
                # Not the right to change permissions, so it can be undone.
                icacls(folder, "/deny", f"{EVERYONE}:(RD,WD,AD,DC)")
                with self.assertRaises(PermissionError):
                    (folder / "probe").write_text("")
                try:
                    result = self.run_app()
                finally:
                    icacls(folder, "/remove:d", EVERYONE)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn(str(folder), result.stderr)
                self.assertNotIn("Traceback", result.stderr)

    def test_a_file_in_place_of_the_folder_is_named_instead_of_a_traceback(self):
        self.state.rmdir()
        self.state.write_text("")
        result = self.run_app()
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn(str(self.state), result.stderr)
        self.assertNotIn("Traceback", result.stderr)

    @unittest.skipUnless(WINDOWS, "Windows ACLs")
    def test_a_folder_that_only_denies_attribute_changes_still_works(self):
        icacls(self.state, "/deny", f"{EVERYONE}:(WA)")
        try:
            with self.assertRaises(PermissionError):  # what crashed v2.6.0
                self.state.chmod(0o700)
            result = self.run_app()
        finally:
            icacls(self.state, "/remove:d", EVERYONE)
        self.assertIn("REACHED_SERVER", result.stderr)

    @unittest.skipUnless(WINDOWS, "Windows ACLs")
    def test_a_new_folder_keeps_the_inherited_permissions(self):
        # mkdir(mode=0o700) would drop this entry on CPython 3.11.10+/3.12.4+.
        icacls(self.home, "/grant", f"{USERS}:(OI)(CI)(RX)")
        folder = self.home / "new"
        fileio.make_private_dir(folder)
        self.assertIn(r"BUILTIN\Users", icacls(folder))


class CheckPrivateDirTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.folder = Path(directory.name)

    def test_leaves_nothing_behind_and_accepts_missing_files(self):
        fileio.check_private_dir(self.folder, [self.folder / "missing.json"])
        self.assertEqual(list(self.folder.iterdir()), [])

    @unittest.skipUnless(hasattr(os, "geteuid") and os.geteuid() != 0, "needs a non-root POSIX user")
    def test_reports_an_unreadable_file(self):
        file = self.folder / "config.json"
        file.write_text("{}")
        file.chmod(0)
        with self.assertRaises(PermissionError):
            fileio.check_private_dir(self.folder, [file])


class FailStartupTests(unittest.TestCase):
    def test_windows_without_a_console_shows_a_message_box(self):
        ctypes = mock.Mock()
        with mock.patch.object(app.sys, "platform", "win32"), mock.patch.object(app.sys, "stderr", None), \
             mock.patch.dict(sys.modules, {"ctypes": ctypes}), self.assertRaises(SystemExit) as stopped:
            app.fail_startup("reason")
        self.assertEqual(stopped.exception.code, 1)
        self.assertEqual(ctypes.windll.user32.MessageBoxW.call_args.args[1], "reason")


class PortTests(unittest.TestCase):
    def start(self, already_running):
        """Run main() while something else listens on its port."""
        with socket.socket() as other, tempfile.TemporaryDirectory() as directory, \
             mock.patch.object(app, "already_running", side_effect=already_running), \
             mock.patch.object(app, "check_storage"), \
             mock.patch.object(app, "webbrowser") as browser, \
             mock.patch.object(app, "fail_startup", side_effect=SystemExit(1)) as fail, \
             mock.patch.object(notifier, "setup_logger", return_value=LOGGER), \
             mock.patch.object(notifier, "STATUS_FILE", Path(directory) / "status.json"), \
             mock.patch.object(notifier, "loop") as loop, \
             mock.patch.object(app.sys, "argv", ["app"]):
            other.bind(("127.0.0.1", 0))
            other.listen()
            with mock.patch.object(app, "PORT", other.getsockname()[1]):
                try:
                    app.main()
                except SystemExit:
                    pass
            loop.assert_not_called()
            return browser, fail

    def test_a_foreign_listener_is_reported(self):
        _browser, fail = self.start([False, False])
        fail.assert_called_once()

    def test_a_copy_that_started_meanwhile_is_shown_instead(self):
        browser, fail = self.start([False, True])
        fail.assert_not_called()
        browser.open.assert_called_once()


class DamagedFileTests(unittest.TestCase):
    CONFIG = {
        "organization_ids": [1], "category": 5, "profile_number": "1", "exam_types": ["Practice"],
        "ntfy_topic": "topic", "current_slot_date": "2030-01-01",
    }
    DAMAGED = (b"", b"\0" * 40, b'{"cookies": ', b"[]")

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        for name in ("CONFIG_FILE", "SESSION_FILE", "STATUS_FILE", "PAUSE_FILE"):
            patcher = mock.patch.object(notifier, name, Path(directory.name) / name)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_a_damaged_session_triggers_a_new_login(self):
        notifier.save_json(notifier.CONFIG_FILE, self.CONFIG)
        for damaged in self.DAMAGED:
            with self.subTest(damaged=damaged), mock.patch.object(notifier, "notify"), \
                 mock.patch.object(notifier.auth_launch, "trigger_auto_refresh") as login:
                notifier.SESSION_FILE.write_bytes(damaged)
                status = notifier.load_status()
                notifier.run_check(LOGGER, status)
                login.assert_called_once()
                self.assertEqual(status["outcome"], "auth_expired")
                self.assertFalse(app.check_session_valid())

    def test_damaged_files_still_leave_the_pages_usable(self):
        with app.ThreadingServer(("127.0.0.1", 0), app.AppHandler) as server:
            port = server.server_address[1]
            threading.Thread(target=server.serve_forever, daemon=True).start()
            login_only = json.dumps({"login_method": "mobywatel"}).encode()
            with mock.patch.object(app.AppHandler, "guard_port", port):
                for content in (*self.DAMAGED, login_only):
                    notifier.CONFIG_FILE.write_bytes(content)
                    notifier.SESSION_FILE.write_bytes(b"\0")
                    for page in ("/", "/settings"):
                        with self.subTest(content=content, page=page), \
                             urllib.request.urlopen(f"http://127.0.0.1:{port}{page}", timeout=10) as response:
                            self.assertEqual(response.status, 200)
            server.shutdown()

    def test_a_damaged_config_waits_for_setup(self):
        for damaged in self.DAMAGED:
            with self.subTest(damaged=damaged):
                notifier.CONFIG_FILE.write_bytes(damaged)
                status = notifier.load_status()
                notifier.run_check(LOGGER, status)
                self.assertEqual(status["outcome"], "setup_incomplete")

    def test_a_damaged_status_starts_empty(self):
        for damaged in self.DAMAGED:
            with self.subTest(damaged=damaged):
                notifier.STATUS_FILE.write_bytes(damaged)
                self.assertEqual(notifier.load_status(), notifier.empty_status())


if __name__ == "__main__":
    unittest.main()
