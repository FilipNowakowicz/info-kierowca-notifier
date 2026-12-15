import json
import unittest
import urllib.error
from unittest import mock

from info_kierowca_notifier import ntfy_transport, telegram_transport

ENV = {
    telegram_transport.TOKEN_ENV: "123:SECRET-TOKEN",
    telegram_transport.CHAT_ID_ENV: "42",
}


class _Response:
    def __init__(self, status=200):
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


class TelegramSendTests(unittest.TestCase):
    def test_not_configured_without_both_values(self):
        self.assertFalse(telegram_transport.configured({}))
        self.assertFalse(telegram_transport.configured({telegram_transport.TOKEN_ENV: "x"}))
        ok, detail = telegram_transport.send("T", "M", environ={})
        self.assertFalse(ok)

    def test_message_is_html_escaped_with_copyable_code_and_button(self):
        sent = []
        with mock.patch.object(telegram_transport.tls_transport, "urlopen",
                               side_effect=lambda r, timeout: sent.append(r) or _Response()):
            ok, detail = telegram_transport.send(
                "Slot <found>", "A & B", click="https://info-kierowca.pl/cases",
                copy_text="tok_1", priority="low", environ=ENV,
            )
        self.assertTrue(ok)
        request = sent[0]
        self.assertTrue(request.full_url.endswith("/sendMessage"))
        payload = json.loads(request.data)
        self.assertEqual(payload["chat_id"], "42")
        self.assertEqual(payload["text"], "<b>Slot &lt;found&gt;</b>\n\nA &amp; B\n\n<tg-spoiler><code>tok_1</code></tg-spoiler>")
        self.assertTrue(payload["disable_notification"])
        self.assertEqual(payload["reply_markup"]["inline_keyboard"][0][0]["url"],
                         "https://info-kierowca.pl/cases")

    def test_explicit_https_button_wins_over_an_app_link(self):
        sent = []
        with mock.patch.object(telegram_transport.tls_transport, "urlopen",
                               side_effect=lambda r, timeout: sent.append(r) or _Response()):
            telegram_transport.send("T", "M", click="mobywatel://app/x", environ=ENV,
                                    button=("Open mObywatel", "https://vpn.example/mobywatel"))
        button = json.loads(sent[0].data)["reply_markup"]["inline_keyboard"][0][0]
        self.assertEqual(button, {"text": "Open mObywatel", "url": "https://vpn.example/mobywatel"})

    def test_app_links_get_no_button(self):
        sent = []
        with mock.patch.object(telegram_transport.tls_transport, "urlopen",
                               side_effect=lambda r, timeout: sent.append(r) or _Response()):
            telegram_transport.send("T", "M", click="mobywatel://app/x", environ=ENV)
        self.assertNotIn("reply_markup", json.loads(sent[0].data))

    def test_attachment_goes_as_photo_with_caption(self):
        sent = []
        with mock.patch.object(telegram_transport.tls_transport, "urlopen",
                               side_effect=lambda r, timeout: sent.append(r) or _Response()):
            ok, _ = telegram_transport.send("T", "M", attachment=b"\x89PNGdata",
                                            copy_text="tok", environ=ENV)
        self.assertTrue(ok)
        self.assertTrue(sent[0].full_url.endswith("/sendPhoto"))
        self.assertIn(b"\x89PNGdata", sent[0].data)
        self.assertIn(b"<tg-spoiler><code>tok</code></tg-spoiler>", sent[0].data)

    def test_failures_never_reveal_the_token(self):
        errors = [
            urllib.error.HTTPError("https://api.telegram.org/bot123:SECRET-TOKEN/x", 401, "no", {}, None),
            urllib.error.URLError("https://api.telegram.org/bot123:SECRET-TOKEN timed out"),
        ]
        for error in errors:
            with mock.patch.object(telegram_transport.tls_transport, "urlopen", side_effect=error):
                ok, detail = telegram_transport.send("T", "M", environ=ENV)
            self.assertFalse(ok)
            self.assertNotIn("SECRET", detail)

    def test_long_body_is_dropped_before_the_code(self):
        text = telegram_transport.format_text("Title", "x" * 5000, "tok", limit=100)
        self.assertEqual(text, "<b>Title</b>\n\n<tg-spoiler><code>tok</code></tg-spoiler>")


class FanOutTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict("os.environ", ENV)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_telegram_success_counts_even_when_ntfy_is_unreachable(self):
        def urlopen(request, timeout):
            if "ntfy.sh" in request.full_url:
                raise urllib.error.URLError("timed out")
            return _Response()

        with mock.patch.object(ntfy_transport.tls_transport, "urlopen", side_effect=urlopen):
            outcome = ntfy_transport.push_ntfy("topic", "T", "M")
        self.assertTrue(outcome.ok)
        self.assertIn("Telegram: sent.", outcome.detail)
        self.assertIn("Could not reach ntfy", outcome.detail)

    def test_both_failing_is_a_failure(self):
        with mock.patch.object(ntfy_transport.tls_transport, "urlopen",
                               side_effect=urllib.error.URLError("down")):
            outcome = ntfy_transport.push_ntfy("topic", "T", "M")
        self.assertFalse(outcome.ok)

    def test_telegram_alone_works_without_a_topic(self):
        with mock.patch.object(ntfy_transport.tls_transport, "urlopen", return_value=_Response()) as urlopen:
            outcome = ntfy_transport.push_ntfy(None, "T", "M")
        self.assertTrue(outcome.ok)
        urlopen.assert_called_once()


if __name__ == "__main__":
    unittest.main()
