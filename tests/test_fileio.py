import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from info_kierowca_notifier import fileio, notifier, paths


class PrivateDirTests(unittest.TestCase):
    # Windows: chmod on a directory needs FILE_WRITE_ATTRIBUTES, which the user
    # lacks when it was created elevated or by another account (WinError 5).
    def _make(self, make, os_module, os_name):
        denied = Mock(side_effect=PermissionError(13, "Access is denied"))
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "state" / "info-kierowca-notifier"
            with patch.object(os_module, "name", os_name), patch.object(Path, "chmod", denied):
                result = make(target)
            self.assertTrue(target.is_dir())
        return result, target, denied

    def test_windows_skips_the_chmod_that_could_be_denied(self):
        for make, os_module in (
            (fileio.make_private_dir, fileio.os),
            (paths._make_private_dir, paths.os),
        ):
            with self.subTest(make=make.__qualname__):
                result, target, denied = self._make(make, os_module, "nt")
                self.assertEqual(result, target)
                denied.assert_not_called()

    def test_windows_does_not_pass_a_mode_to_mkdir(self):
        # Since CPython 3.11.10/3.12.4, mode=0o700 replaces the inherited ACL
        # and can lock the user out of a directory first created elevated.
        for make, os_module in (
            (fileio.make_private_dir, fileio.os),
            (paths._make_private_dir, paths.os),
        ):
            with self.subTest(make=make.__qualname__):
                target = Path("state")
                with patch.object(os_module, "name", "nt"), patch.object(Path, "mkdir") as mkdir:
                    make(target)
                mkdir.assert_called_once_with(parents=True, exist_ok=True)

    def test_posix_still_tightens_an_existing_directory(self):
        for make, os_module in (
            (fileio.make_private_dir, fileio.os),
            (paths._make_private_dir, paths.os),
        ):
            with self.subTest(make=make.__qualname__):
                chmod = Mock()
                with tempfile.TemporaryDirectory() as directory:
                    target = Path(directory)
                    with patch.object(os_module, "name", "posix"), patch.object(Path, "chmod", chmod):
                        make(target)
                chmod.assert_called_once_with(0o700)

    def test_ensure_state_dir_survives_a_denied_chmod_on_windows(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / ".local" / "state" / "info-kierowca-notifier"
            denied = Mock(side_effect=PermissionError(13, "Access is denied"))
            with patch.object(paths, "STATE_DIR", state), patch.object(paths.os, "name", "nt"), \
                 patch.object(Path, "chmod", denied):
                self.assertEqual(paths.ensure_state_dir(), state)
            self.assertTrue(state.is_dir())
            denied.assert_not_called()


class ReplaceTests(unittest.TestCase):
    def _replace_with(self, os_name, failures):
        replace = Mock(side_effect=[PermissionError(13, "denied")] * failures + [None])
        sleeper = Mock()
        with patch.object(fileio.os, "replace", replace), patch.object(fileio.os, "name", os_name):
            fileio.replace("src", "dst", attempts=5, sleeper=sleeper)
        return replace, sleeper

    def test_windows_retries_a_rename_a_reader_briefly_blocks(self):
        replace, sleeper = self._replace_with("nt", failures=2)
        self.assertEqual(replace.call_count, 3)
        self.assertEqual(sleeper.call_count, 2)

    def test_windows_gives_up_after_the_last_attempt(self):
        with self.assertRaises(PermissionError):
            self._replace_with("nt", failures=5)

    def test_posix_does_not_retry_a_denied_rename(self):
        with self.assertRaises(PermissionError):
            self._replace_with("posix", failures=1)


class SaveJsonTests(unittest.TestCase):
    def test_status_save_survives_a_briefly_blocked_rename(self):
        # The Windows case: the dashboard is reading status.json at the moment
        # the poll loop renames the new copy over it.
        real_replace = fileio.os.replace
        calls = []

        def flaky(source, destination):
            calls.append(destination)
            if len(calls) == 1:
                raise PermissionError(13, "in use")
            real_replace(source, destination)

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "status.json"
            with patch.object(fileio.os, "replace", flaky), \
                 patch.object(fileio.os, "name", "nt"), \
                 patch.object(fileio.time, "sleep"):
                notifier.save_json(path, {"outcome": "no_slot"})
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), {"outcome": "no_slot"})
            self.assertEqual(len(calls), 2)
            self.assertEqual(list(Path(directory).iterdir()), [path])


if __name__ == "__main__":
    unittest.main()
