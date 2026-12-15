"""The wake-up alarm: a Pushover emergency alarm when a reservation is
created and needs paying (2026-12-14)."""
import json
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

from info_kierowca_notifier import alarm_transport, app, ntfy_transport, paths
from info_kierowca_notifier.web import localization, server

sys.path.insert(0, str(Path(__file__).parent))
from test_local_http_guard import post_handler  # noqa: E402


class _Response:
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


ALARM_ENV = {alarm_transport.TOKEN_ENV: "app-token", alarm_transport.USER_ENV: "user-key"}


class AlarmTests(unittest.TestCase):
    def test_emergency_fields(self):
        fields = alarm_transport.build_fields(
            "RESERVED", "pay by 03:45", click="https://info-kierowca.pl/cases",
            token="a", user="u")
        self.assertEqual(fields["priority"], "2")
        self.assertGreaterEqual(int(fields["retry"]), 30)
        self.assertEqual(fields["url"], "https://info-kierowca.pl/cases")
        self.assertNotIn("url", alarm_transport.build_fields(
            "T", "M", click="mobywatel://x", token="a", user="u"))

    def test_failures_never_expose_the_token(self):
        with mock.patch.object(alarm_transport.tls_transport, "urlopen",
                               side_effect=OSError("https://x?token=app-token")):
            ok, detail = alarm_transport.send("T", "M", environ=ALARM_ENV)
        self.assertFalse(ok)
        self.assertNotIn("app-token", detail)

    def test_telegram_and_the_alarm_both_get_the_reservation_push(self):
        from info_kierowca_notifier import telegram_transport
        env = dict(ALARM_ENV, **{telegram_transport.TOKEN_ENV: "1:t", telegram_transport.CHAT_ID_ENV: "42"})
        down = ntfy_transport.NotificationOutcome(ntfy_transport.NETWORK_ERROR, "down")
        with mock.patch.dict(os.environ, env), \
                mock.patch.object(telegram_transport, "send", return_value=(False, "tg down")) as tg, \
                mock.patch.object(alarm_transport, "send", return_value=(True, "rang")) as ring, \
                mock.patch.object(ntfy_transport, "_push_ntfy_only", return_value=down):
            outcome = ntfy_transport.push_ntfy("topic", "RESERVED", "pay", alarm=True)
            plain = ntfy_transport.push_ntfy("topic", "Slot", "x")
        self.assertTrue(outcome.ok)
        self.assertEqual(tg.call_count, 2)
        ring.assert_called_once()
        self.assertFalse(plain.ok)

    def test_only_the_reservation_push_rings_and_counts_as_delivered(self):
        with mock.patch.dict(os.environ, ALARM_ENV), \
                mock.patch.object(alarm_transport, "send", return_value=(True, "rang")) as ring, \
                mock.patch.object(ntfy_transport, "_push_ntfy_only", return_value=
                                  ntfy_transport.NotificationOutcome(
                                      ntfy_transport.NETWORK_ERROR, "down")):
            calm = ntfy_transport.push_ntfy("topic", "Logged in", "ok", priority="low")
            found = ntfy_transport.push_ntfy("topic", "Slot within range!", "x", priority="urgent")
            ring.assert_not_called()
            self.assertFalse(calm.ok)
            self.assertFalse(found.ok)
            urgent = ntfy_transport.push_ntfy("topic", "RESERVED", "pay", priority="urgent",
                                              click="https://info-kierowca.pl/cases", alarm=True)
        ring.assert_called_once()
        self.assertTrue(urgent.ok)

    def test_alarm_alone_without_topic(self):
        with mock.patch.dict(os.environ, ALARM_ENV), \
                mock.patch.object(alarm_transport.tls_transport, "urlopen",
                                  return_value=_Response()) as opened:
            outcome = ntfy_transport.push_ntfy(None, "RESERVED", "pay", priority="urgent", alarm=True)
        self.assertTrue(outcome.ok)
        self.assertEqual(opened.call_args[0][0].full_url, alarm_transport.API_URL)

    def test_booking_rings_only_when_the_reservation_exists(self):
        from info_kierowca_notifier.booking import reservation
        with mock.patch.object(reservation.ntfy_transport, "push_ntfy",
                               return_value=ntfy_transport.NotificationOutcome(ntfy_transport.SUCCESS, "")) as push:
            reservation.push_ntfy("t", "rejected", "x", priority="urgent")
            reservation.push_ntfy("t", "RESERVED", "pay", priority="urgent", alarm=True)
        self.assertEqual([c.kwargs["alarm"] for c in push.call_args_list], [False, True])


class TestAlarmEndpointTests(unittest.TestCase):
    def setUp(self):
        app.AppHandler.logger = mock.Mock()

    def post(self):
        handler = post_handler(path="/test-alarm")
        handler.do_POST()
        code, body, _ = handler.sent[-1]
        return code, json.loads(body)

    def test_not_set_up(self):
        with mock.patch.object(alarm_transport, "configured", return_value=False), \
                mock.patch.object(alarm_transport, "send") as send:
            code, body = self.post()
        self.assertEqual(code, 400)
        send.assert_not_called()

    def test_sends_one_short_alarm(self):
        with mock.patch.object(alarm_transport, "configured", return_value=True), \
                mock.patch.object(alarm_transport, "send", return_value=(True, "sent")) as send:
            code, body = self.post()
        self.assertEqual((code, body["ok"]), (200, True))
        self.assertEqual(send.call_args.kwargs["expire"], alarm_transport.TEST_EXPIRE_SECONDS)

    def test_failure(self):
        with mock.patch.object(alarm_transport, "configured", return_value=True), \
                mock.patch.object(alarm_transport, "send", return_value=(False, "down")):
            code, body = self.post()
        self.assertEqual((code, body["ok"]), (502, False))

    def test_expire_reaches_pushover(self):
        fields = alarm_transport.build_fields("T", "M", token="a", user="b", expire=300)
        self.assertEqual(fields["expire"], "300")


class AlarmStatusTests(unittest.TestCase):
    def test_empty_status_says_off(self):
        self.assertFalse(paths.empty_status()["alarm_enabled"])

    def test_alarm_flag_reaches_the_page(self):
        with mock.patch.object(alarm_transport, "configured", return_value=True):
            page = app.render_wizard(None).decode("utf-8")
        self.assertIn('const ALARM = {"configured": true};', page)

    def test_dashboard_and_settings_show_it(self):
        self.assertIn('data.alarm_enabled', server.PAGE)
        for text in ("Wake-up alarm on", "Send test alarm", "Not set up"):
            self.assertIn(json.dumps(text), localization.LOCALIZATION_SCRIPT)


if __name__ == "__main__":
    unittest.main()
