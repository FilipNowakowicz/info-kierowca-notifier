import base64
import json
import shutil
import subprocess
import unittest
from contextlib import contextmanager
from unittest import mock

from info_kierowca_notifier import ntfy_transport
from info_kierowca_notifier.auth import qr_push
from info_kierowca_notifier.auth import session as auto_refresh_session


TOKEN = "8;D;1;;;9216;;9d9ae9eb-d866-49e9-81d9-cb49c6976296;1796800631;1796800931;prod-a6;0;3;;"
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
DATA_URL = "data:image/png;base64," + base64.b64encode(PNG).decode()


class _Response:
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


class DeepLinkTests(unittest.TestCase):
    def test_deep_link_matches_the_official_page(self):
        self.assertEqual(
            qr_push.deep_link(TOKEN), "mobywatel://app/institutions?qrCode=" + TOKEN
        )

    def test_unusual_tokens_are_refused(self):
        for token in ("", None, "a b", "zażółć", "x" * 513, "line\nbreak"):
            self.assertIsNone(qr_push.deep_link(token), token)

    def test_decode_image_accepts_only_png_data_urls(self):
        self.assertEqual(qr_push.decode_image(DATA_URL), PNG)
        self.assertIsNone(qr_push.decode_image("data:image/png;base64,!!!"))
        self.assertIsNone(qr_push.decode_image("https://example.invalid/qr.png"))
        self.assertIsNone(
            qr_push.decode_image("data:image/png;base64," + base64.b64encode(b"GIF89a").decode())
        )


class FakePage:
    def __init__(self):
        self.token = None
        self.expired = False
        self.refresh_clicks = 0
        self.fail = False

    def evaluate(self, expression):
        if self.fail:
            raise ConnectionError("mid-navigation")
        if expression == qr_push.READ_QR_JS:
            return {"token": self.token, "image": DATA_URL} if self.token else None
        if expression == qr_push.REFRESH_QR_JS:
            self.refresh_clicks += 1
            return self.expired
        raise AssertionError(expression)


class QrLoginPusherTests(unittest.TestCase):
    def setUp(self):
        self.now = 1000.0
        self.page = FakePage()
        self.pushed = []
        self.exhausted = 0

        def push_exhausted():
            self.exhausted += 1

        self.pusher = qr_push.QrLoginPusher(
            self.page.evaluate,
            lambda link, image, number: self.pushed.append((link, image, number)),
            push_exhausted,
            clock=lambda: self.now,
            max_codes=2,
        )

    def test_nothing_happens_before_a_code_exists(self):
        self.pusher.tick()
        self.page.fail = True
        self.pusher.tick()
        self.assertEqual(self.pushed, [])

    def test_each_code_is_pushed_once(self):
        self.page.token = TOKEN
        for _ in range(5):
            self.pusher.tick()
        self.assertEqual(self.pushed, [(qr_push.DEEP_LINK_PREFIX + TOKEN, PNG, 1)])
        self.assertEqual(self.page.refresh_clicks, 0)

    def test_expired_codes_are_refreshed_until_the_cap(self):
        self.page.token = TOKEN
        self.pusher.tick()
        self.now += qr_push.QR_LIFETIME_SECONDS + qr_push.REFRESH_GRACE_SECONDS
        self.page.expired = True
        self.pusher.tick()
        self.assertEqual(self.page.refresh_clicks, 1)

        self.page.token = TOKEN + "2"
        self.page.expired = False
        self.pusher.tick()
        self.assertEqual([number for _, _, number in self.pushed], [1, 2])

        self.now += qr_push.QR_LIFETIME_SECONDS + qr_push.REFRESH_GRACE_SECONDS
        self.pusher.tick()
        self.pusher.tick()
        self.assertEqual(self.page.refresh_clicks, 1)
        self.assertEqual(self.exhausted, 1)

    def test_a_missing_refresh_button_is_retried_later_not_every_tick(self):
        self.page.token = TOKEN
        self.pusher.tick()
        self.now += qr_push.QR_LIFETIME_SECONDS + qr_push.REFRESH_GRACE_SECONDS
        self.pusher.tick()
        self.pusher.tick()
        self.assertEqual(self.page.refresh_clicks, 1)
        self.now += qr_push.REFRESH_RETRY_SECONDS
        self.pusher.tick()
        self.assertEqual(self.page.refresh_clicks, 2)


class AttachmentTransportTests(unittest.TestCase):
    def test_attachment_click_and_actions_are_sent(self):
        link = qr_push.DEEP_LINK_PREFIX + TOKEN
        actions = [{"action": "view", "label": "Open mObywatel", "url": link}]
        with mock.patch(
            "info_kierowca_notifier.ntfy_transport.tls_transport.urlopen",
            return_value=_Response(),
        ) as urlopen:
            outcome = ntfy_transport.push_ntfy(
                "private-topic", "Title", "Tap — teraz", click=link, actions=actions,
                attachment=PNG, filename="qr.png",
            )
        self.assertTrue(outcome.ok)
        request = urlopen.call_args.args[0]
        self.assertEqual(request.get_method(), "PUT")
        self.assertEqual(request.data, PNG)
        self.assertEqual(request.get_header("Filename"), "qr.png")
        self.assertEqual(request.get_header("Click"), link)
        self.assertEqual(json.loads(request.get_header("Actions")), actions)
        self.assertTrue(request.get_header("Message").startswith("=?utf-8?"))

    def test_plain_pushes_are_unchanged(self):
        with mock.patch(
            "info_kierowca_notifier.ntfy_transport.tls_transport.urlopen",
            return_value=_Response(),
        ) as urlopen:
            ntfy_transport.push_ntfy("private-topic", "Title", "Body")
        request = urlopen.call_args.args[0]
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(request.data, b"Body")
        for header in ("Click", "Actions", "Filename", "Message"):
            self.assertIsNone(request.get_header(header))


class SessionQrPushTests(unittest.TestCase):
    def _config(self, **values):
        config_file = mock.Mock()
        config_file.read_text.return_value = json.dumps(values)
        return mock.patch.object(auto_refresh_session, "CONFIG_FILE", config_file)

    def test_code_push_goes_to_the_configured_topic(self):
        with self._config(ntfy_topic="private-topic"), mock.patch.object(
            auto_refresh_session.ntfy_transport, "push_ntfy"
        ) as push:
            auto_refresh_session.push_qr_code("mobywatel://x", PNG, 1)
        args, kwargs = push.call_args
        self.assertEqual(args[0], "private-topic")
        self.assertEqual(kwargs["click"], "mobywatel://x")
        self.assertEqual(kwargs["attachment"], PNG)
        self.assertEqual(kwargs["priority"], "high")

    def test_code_push_respects_the_relogin_alert_switch(self):
        with self._config(ntfy_topic="private-topic", phone_alerts_relogin=False), \
                mock.patch.object(auto_refresh_session.ntfy_transport, "push_ntfy") as push:
            outcome = auto_refresh_session.push_qr_code("mobywatel://x", PNG, 1)
        push.assert_not_called()
        self.assertEqual(outcome.kind, ntfy_transport.NOT_CONFIGURED)


class CaptureRegistrationTests(unittest.TestCase):
    def test_registration_socket_stays_open_until_login_finishes(self):
        events = []
        target = mock.Mock(id="login")
        connection = object()

        @contextmanager
        def socket(_url):
            events.append("socket opened")
            try:
                yield connection
            finally:
                events.append("socket closed")

        with mock.patch.object(qr_push.cdp_client, "get_page_target", return_value=target), \
             mock.patch.object(qr_push.cdp_client, "cdp_socket", side_effect=socket), \
             mock.patch.object(qr_push.cdp_client, "cdp_call") as call:
            with qr_push.register_capture("127.0.0.1", 9333, target):
                call.assert_any_call(
                    connection, 2, "Page.addScriptToEvaluateOnNewDocument",
                    {"source": qr_push.QR_CAPTURE_JS},
                )
                self.assertEqual(events, ["socket opened"])

        self.assertEqual(events, ["socket opened", "socket closed"])


@unittest.skipUnless(shutil.which("node"), "node is required for the in-page capture test")
class CaptureScriptTests(unittest.TestCase):
    def run_page(self, hostname, response_type):
        body = json.dumps({"token": TOKEN, "value": DATA_URL})
        script = """
        const listeners = [];
        class XMLHttpRequest {
          open(method, url) { this.url = url; }
          addEventListener(name, fn) { listeners.push([this, fn]); }
          send() {}
        }
        global.XMLHttpRequest = XMLHttpRequest;
        global.window = global;
        global.location = { hostname: %(host)s };
        eval(%(capture)s);
        const xhr = new XMLHttpRequest();
        xhr.open('GET', 'api/login/auth/qr-code');
        xhr.status = 200;
        xhr.responseType = %(rtype)s;
        if (xhr.responseType === 'json') xhr.response = JSON.parse(%(body)s);
        else xhr.responseText = %(body)s;
        const other = new XMLHttpRequest();
        other.open('GET', 'api/other');
        for (const [target, fn] of listeners) fn.call(target);
        console.log(JSON.stringify(eval(%(read)s)));
        """ % {
            "host": json.dumps(hostname),
            "capture": json.dumps(qr_push.QR_CAPTURE_JS),
            "rtype": json.dumps(response_type),
            "body": json.dumps(body),
            "read": json.dumps(qr_push.READ_QR_JS),
        }
        completed = subprocess.run(
            ["node", "-e", script], check=True, capture_output=True, text=True
        )
        return json.loads(completed.stdout)

    def test_captures_text_and_json_responses(self):
        for response_type in ("", "json"):
            self.assertEqual(
                self.run_page(qr_push.QR_HOST, response_type),
                {"token": TOKEN, "image": DATA_URL},
            )

    def test_other_hosts_are_left_alone(self):
        self.assertIsNone(self.run_page("login.gov.pl", ""))


if __name__ == "__main__":
    unittest.main()
