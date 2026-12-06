import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from info_kierowca_notifier import fileio, notifier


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
