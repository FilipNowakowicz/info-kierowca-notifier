"""The dashboard's "Last successful search" must be right in any browser time zone."""
import unittest
from datetime import datetime

from info_kierowca_notifier import notifier


class LastSearchTimeZoneTests(unittest.TestCase):
    def test_the_time_carries_its_offset(self):
        # Without one, a browser reads the server's local time as its own.
        status = {}
        notifier._record_successful_search(status, now_ts=1_800_000_000)
        written = datetime.fromisoformat(status["last_successful_search"])
        self.assertIsNotNone(written.utcoffset())
        self.assertEqual(written.timestamp(), 1_800_000_000)


if __name__ == "__main__":
    unittest.main()
