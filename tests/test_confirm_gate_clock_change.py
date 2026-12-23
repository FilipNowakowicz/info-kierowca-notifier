"""The 15-minute gate between bookings lasts 15 real minutes on clock-change nights."""
import json
import os
import tempfile
import time
import unittest
from datetime import datetime as real_datetime, timezone
from pathlib import Path
from unittest import mock

from info_kierowca_notifier.booking import launch, reschedule, reservation

# In Poland the clock goes 02:00 -> 03:00 at 01:00 UTC on 28 March 2027 and
# 03:00 -> 02:00 at 01:00 UTC on 31 October 2027.
SPRING = real_datetime(2027, 3, 28, 1, 0, tzinfo=timezone.utc).timestamp()
AUTUMN = real_datetime(2027, 10, 31, 1, 0, tzinfo=timezone.utc).timestamp()


def clock_at(timestamp):
    class Clock(real_datetime):
        @classmethod
        def now(cls, tz=None):
            return cls.fromtimestamp(timestamp, tz)
    return Clock


@unittest.skipUnless(hasattr(time, "tzset"), "needs a settable time zone")
class ClockChangeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.gate = Path(tmp.name) / "gate"
        for module in (launch, reservation, reschedule):
            patcher = mock.patch.object(module, "RESCHEDULE_CONFIRM_COOLDOWN_FILE", self.gate)
            patcher.start()
            self.addCleanup(patcher.stop)
        # Registered before the zone is patched, so it runs after the restore.
        self.addCleanup(time.tzset)
        zone = mock.patch.dict(os.environ, {"TZ": "CET-1CEST,M3.5.0,M10.5.0/3"})
        zone.start()
        self.addCleanup(zone.stop)
        time.tzset()

    def active(self, at):
        with mock.patch.object(launch, "datetime", clock_at(at)):
            return launch.confirm_reschedule_cooldown_active()

    def test_the_gate_lasts_fifteen_minutes(self):
        for module in (reservation, reschedule):
            for name, change in (("spring", SPRING), ("autumn", AUTUMN)):
                # Written 5 minutes before the change, and 10 minutes into the
                # hour after it (in autumn that hour is a repeat).
                for written in (change - 300, change + 600):
                    with self.subTest(module=module.__name__, season=name, written=written - change):
                        with mock.patch.object(module, "datetime", clock_at(written)):
                            self.assertTrue(module.record_confirm_cooldown("CREATED"))
                        self.assertTrue(self.active(written + 60))
                        self.assertTrue(self.active(written + 14 * 60))
                        self.assertFalse(self.active(written + 16 * 60))

    def test_a_gate_written_by_an_older_version_still_holds(self):
        # Local time without an offset, 5 minutes before the spring change.
        for raw in ("2027-03-28T01:55:00", json.dumps({"attempted_at": "2027-03-28T01:55:00"})):
            with self.subTest(raw=raw):
                self.gate.write_text(raw, encoding="utf-8")
                self.assertTrue(self.active(SPRING + 60))
                self.assertFalse(self.active(SPRING + 11 * 60))


if __name__ == "__main__":
    unittest.main()
