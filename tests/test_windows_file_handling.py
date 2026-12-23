"""Windows file handling: shared state files, the relogin lock and session.json."""
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from info_kierowca_notifier import fileio


class UniqueTemporaryFileTests(unittest.TestCase):
    def test_concurrent_writers_never_share_a_temporary_file(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "session.json"
            barrier = threading.Barrier(8)
            errors = []

            def write(index):
                try:
                    barrier.wait()
                    fileio.write_private_text(path, json.dumps({"writer": index}))
                except BaseException as error:
                    errors.append(error)

            threads = [threading.Thread(target=write, args=(i,)) for i in range(8)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            self.assertEqual(errors, [])
            self.assertIn(json.loads(path.read_text(encoding="utf-8"))["writer"], range(8))
            self.assertEqual(list(Path(directory).iterdir()), [path])


class ExclusiveGuardTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "state.json"

    def test_holders_never_overlap(self):
        inside = []
        overlaps = []
        barrier = threading.Barrier(8)

        def hold():
            barrier.wait()
            with fileio.exclusive(self.path):
                inside.append(1)
                if len(inside) > 1:
                    overlaps.append(len(inside))
                time.sleep(0.005)
                inside.pop()

        threads = [threading.Thread(target=hold) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(overlaps, [])
        self.assertEqual(inside, [])

    def test_a_held_guard_times_out_instead_of_hanging(self):
        errors = []

        def contend():
            try:
                with fileio.exclusive(self.path, timeout=0.05):
                    pass
            except TimeoutError as exc:
                errors.append(exc)

        with fileio.exclusive(self.path):
            thread = threading.Thread(target=contend)
            thread.start()
            thread.join()
        self.assertEqual(len(errors), 1)
        with fileio.exclusive(self.path, timeout=0.05):
            pass  # released again


class GuardedReloginLockTests(unittest.TestCase):
    def setUp(self):
        from info_kierowca_notifier.auth import launch as auth_launch
        from info_kierowca_notifier.auth import relogin_control
        from info_kierowca_notifier.auth import session as auth_session
        self.auth_launch, self.control, self.auth_session = auth_launch, relogin_control, auth_session
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.lock = Path(directory.name) / "auto-refresh.lock"
        self.request = Path(directory.name) / "auto-refresh.restart"
        for target, name, value in (
            (auth_session, "LOCK_FILE", self.lock),
            (auth_session, "RESTART_REQUEST_FILE", self.request),
            (auth_session, "ensure_state_dir", lambda: None),
            (auth_launch, "AUTO_REFRESH_LOCK", self.lock),
        ):
            patcher = mock.patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_many_helpers_racing_over_a_stale_lock_leave_one_owner(self):
        self.control.write_lock(self.lock, self.control.ReloginOwner(1, "dead"))

        def alive(pid):
            time.sleep(0.002)  # widen the check-then-clear window
            return pid >= 1000

        barrier = threading.Barrier(10)
        results = []

        def take(index):
            owner = self.control.ReloginOwner(1000 + index, f"token-{index}")
            barrier.wait()
            results.append((self.auth_session.acquire_lock(owner), owner))

        with mock.patch.object(self.control, "process_alive", side_effect=alive):
            threads = [threading.Thread(target=take, args=(i,)) for i in range(10)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()

        winners = [owner for won, owner in results if won]
        self.assertEqual(len(winners), 1)
        self.assertEqual(self.control.read_lock(self.lock), winners[0])
        self.auth_session.release_lock(winners[0])  # Windows can't delete a file still open

    def test_the_launcher_keeps_a_live_lock_and_clears_a_dead_one(self):
        self.control.write_lock(self.lock, self.control.ReloginOwner(4242, "live"))
        with mock.patch.object(self.control, "process_alive", return_value=True):
            self.assertEqual(self.auth_launch._clear_stale_lock(), 4242)
        self.assertTrue(self.lock.exists())
        with mock.patch.object(self.control, "process_alive", return_value=False):
            self.assertIsNone(self.auth_launch._clear_stale_lock())
        self.assertFalse(self.lock.exists())


if __name__ == "__main__":
    unittest.main()
