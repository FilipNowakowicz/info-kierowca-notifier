"""The create observer against a fake DevTools socket."""
import contextlib
import json
import socket
import struct
import threading
import time
import unittest
from unittest.mock import Mock, patch

from info_kierowca_notifier.booking import reservation

SOCKET_TIMEOUT = 0.2


def frame(message):
    data = json.dumps(message).encode()
    header = bytes([len(data)]) if len(data) < 126 else b"\x7e" + struct.pack(">H", len(data))
    return b"\x81" + header + data


class CreateObserverTests(unittest.TestCase):
    def setUp(self):
        self.ours, self.chrome = socket.socketpair()
        self.addCleanup(self.ours.close)
        self.addCleanup(self.chrome.close)
        self.ours.settimeout(SOCKET_TIMEOUT)  # stands in for cdp_socket()'s 5s

    def observe(self):
        self.chrome.sendall(frame({"id": 1, "result": {}}))  # Network.enable
        with (
            patch.object(reservation.cdp_client, "get_page_target"),
            patch.object(reservation.cdp_client, "cdp_socket",
                         return_value=contextlib.nullcontext(self.ours)),
        ):
            return reservation.ReservationCreateObserver("h", 1, Mock(id="tab")).start()

    def test_an_answer_slower_than_the_socket_timeout_is_still_seen(self):
        observer = self.observe()

        def answer():
            time.sleep(SOCKET_TIMEOUT * 3)
            url = "https://info-kierowca.pl" + reservation.CREATE_ENDPOINT_PATH
            self.chrome.sendall(frame({"method": "Network.responseReceived", "params": {
                "requestId": "7", "response": {"url": url, "status": 200}}}))
            self.chrome.sendall(frame({"method": "Network.loadingFinished", "params": {"requestId": "7"}}))
            self.chrome.sendall(frame({"id": 9001, "result": {"body": json.dumps({"id": "abc"})}}))

        thread = threading.Thread(target=answer, daemon=True)
        thread.start()
        result = observer.wait(timeout=5)
        thread.join(timeout=5)
        observer.stop()
        self.assertTrue(result.get("ok"), result)
        self.assertEqual(result["reservation_id"], "abc")

    def test_stop_ends_an_observer_that_heard_nothing(self):
        observer = self.observe()
        observer.stop()
        self.assertFalse(observer._thread.is_alive())
        self.assertIsNone(observer.result)


if __name__ == "__main__":
    unittest.main()
