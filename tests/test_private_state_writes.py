"""Every writer of sensitive state keeps its staging copy private.

Checking only the final file's mode misses the window in which the
temporary copy (the whole config.json or session.json) already exists.
These tests look at the temporary file at the moment it is handed to
fileio.replace(), under a permissive umask.
"""

import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from info_kierowca_notifier import fileio, notifier
from info_kierowca_notifier.booking import reschedule, reservation

WRITERS = {
    "fileio.write_private_text": lambda path, data: fileio.write_private_text(path, json.dumps(data)),
    "notifier.save_json": notifier.save_json,
    "reschedule.write_private_json": reschedule.write_private_json,
    "reservation.write_private_json": reservation.write_private_json,
}


class PrivateStateWriteTests(unittest.TestCase):
    @unittest.skipUnless(os.name == "posix", "POSIX permission bits")
    def test_the_temporary_copy_is_owner_only_before_replacement(self):
        real_replace = fileio.replace
        for name, write in WRITERS.items():
            with self.subTest(writer=name), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "config.json"
                modes = []

                def spy(source, destination, *args, **kwargs):
                    modes.append(stat.S_IMODE(os.stat(source).st_mode))
                    return real_replace(source, destination, *args, **kwargs)

                previous = os.umask(0o022)
                try:
                    with patch.object(fileio, "replace", spy):
                        write(path, {"profile_number": "secret"})
                finally:
                    os.umask(previous)
                self.assertEqual(modes, [0o600])
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def test_a_failed_replacement_keeps_the_old_file_and_removes_the_copy(self):
        for name, write in WRITERS.items():
            with self.subTest(writer=name), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "config.json"
                path.write_text('{"old": true}', encoding="utf-8")
                with patch.object(fileio, "replace", side_effect=PermissionError(13, "denied")):
                    with self.assertRaises(PermissionError):
                        write(path, {"new": True})
                self.assertEqual(json.loads(path.read_text(encoding="utf-8")), {"old": True})
                self.assertEqual(list(Path(directory).iterdir()), [path])


if __name__ == "__main__":
    unittest.main()
