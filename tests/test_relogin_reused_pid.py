"""A relogin lock left by a dead helper whose PID now belongs to another program."""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from info_kierowca_notifier.auth import launch, relogin_control
from info_kierowca_notifier.auth import session

# A helper that takes the lock under this test's PID, which outlives it, and
# then dies without cleaning up.
CRASHING_HELPER = """
import os, sys
from pathlib import Path
from info_kierowca_notifier.auth import relogin_control, session
session.LOCK_FILE = Path(sys.argv[1])
session.RESTART_REQUEST_FILE = Path(sys.argv[2])
session.ensure_state_dir = lambda: None
assert session.acquire_lock(relogin_control.ReloginOwner(int(sys.argv[3]), "helper"))
print("locked", flush=True)
sys.stdin.read(1)
os._exit(1)
"""


class ReusedPidTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.lock = Path(tmp.name) / "auto-refresh.lock"
        self.request = Path(tmp.name) / "auto-refresh.restart"
        for target in (
            patch.object(launch, "AUTO_REFRESH_LOCK", self.lock),
            patch.object(session, "LOCK_FILE", self.lock),
            patch.object(session, "RESTART_REQUEST_FILE", self.request),
            patch.object(session, "ensure_state_dir"),
        ):
            target.start()
            self.addCleanup(target.stop)

    def test_the_lock_counts_only_while_its_helper_lives(self):
        helper = subprocess.Popen(
            [sys.executable, "-c", CRASHING_HELPER, str(self.lock), str(self.request), str(os.getpid())],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
        )
        try:
            self.assertEqual(helper.stdout.readline().strip(), "locked")
            self.assertTrue(launch.auto_refresh_in_progress())
            self.assertEqual(launch._clear_stale_lock(), os.getpid())
        finally:
            helper.communicate("x", timeout=20)
        self.assertTrue(self.lock.exists())
        self.assertFalse(launch.auto_refresh_in_progress())
        self.assertIsNone(launch._clear_stale_lock())
        self.assertFalse(self.lock.exists())

    def test_a_released_lock_can_be_taken_again(self):
        for token in ("first", "second"):
            owner = relogin_control.ReloginOwner(os.getpid(), token)
            self.assertTrue(session.acquire_lock(owner))
            self.assertTrue(launch.auto_refresh_in_progress())
            self.assertFalse(session.acquire_lock(relogin_control.ReloginOwner(os.getpid(), "other")))
            session.release_lock(owner)
            self.assertFalse(self.lock.exists())

    def test_a_lock_from_an_older_version_still_goes_by_pid(self):
        relogin_control.write_lock(self.lock, relogin_control.ReloginOwner(os.getpid(), "old"))
        self.assertEqual(launch._clear_stale_lock(), os.getpid())


if __name__ == "__main__":
    unittest.main()
