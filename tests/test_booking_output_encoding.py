"""Issue #111: the booking helper must survive a non-Polish Windows code page."""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from info_kierowca_notifier.booking import reservation

CHILD = """
import sys
from info_kierowca_notifier.console import configure_output
if sys.argv[1] == "configure":
    configure_output(utf8=True)
print("Reservation results opened for WORD Białystok (Theoretical).")
print("Reached 'Podsumowanie wstępnej rezerwacji' and verified the intended slot.")
"""


class BookingOutputEncodingTests(unittest.TestCase):
    def _run_child(self, mode):
        # PYTHONIOENCODING stands in for a Windows CP1251 locale: it gives the
        # redirected stdout the same code page trigger_open_browser()'s
        # plain log-file handle would inherit there.
        env = {**os.environ, "PYTHONIOENCODING": "cp1251"}
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "reschedule.log"
            with open(log, "wb") as out:
                proc = subprocess.run(
                    [sys.executable, "-c", CHILD, mode],
                    stdout=out, stderr=subprocess.STDOUT, env=env, timeout=60,
                )
            return proc.returncode, log.read_bytes()

    def test_a_cp1251_stream_crashes_without_configuration(self):
        code, output = self._run_child("plain")
        self.assertNotEqual(code, 0)
        self.assertIn(b"UnicodeEncodeError", output)

    def test_configured_output_writes_polish_text_as_utf8(self):
        code, output = self._run_child("configure")
        self.assertEqual(code, 0, output)
        text = output.decode("utf-8")
        self.assertIn("WORD Białystok", text)
        self.assertIn("Podsumowanie wstępnej rezerwacji", text)

    def test_main_configures_its_streams_before_doing_anything(self):
        missing = Path(tempfile.gettempdir()) / "ikw-no-such-session.json"
        with mock.patch.object(reservation, "configure_output") as configure, \
             mock.patch.object(reservation.cdp_client, "SESSION_FILE", missing), \
             mock.patch.object(sys, "argv", ["reservation", "--utf8-output"]):
            with self.assertRaises(SystemExit):
                reservation.main()
        configure.assert_called_once_with(utf8=True)


if __name__ == "__main__":
    unittest.main()
