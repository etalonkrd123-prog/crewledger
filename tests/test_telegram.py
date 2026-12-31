"""Offline checks for authorization, replay protection and transport errors."""

import io
import unittest
from unittest.mock import Mock, call, patch
from urllib.error import HTTPError

import telegram_bot as bot


def event(number=11, sender=7, chat=7, kind="private", text="/help"):
    return {
        "update_id": number,
        "message": {
            "from": {"id": sender, "is_bot": False},
            "chat": {"type": kind, "id": chat},
            "text": text,
        },
    }


class TelegramTests(unittest.TestCase):
    def test_strict_configuration(self):
        env = {"TELEGRAM_BOT_TOKEN": "11:fixture_only", "OWNER_IDS": "7, 9"}
        _, owners, path = bot.configuration(env)
        self.assertEqual(owners, {7, 9})
        self.assertEqual(path.as_posix(), "data/crewledger.db")
        for bad in ("", "7,", "-7", "0", "7 9", "*", "name"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                bot.configuration(dict(env, OWNER_IDS=bad))
        with self.assertRaises(ValueError):
            bot.configuration(dict(env, TELEGRAM_BOT_TOKEN="11:bad/token"))

    def test_unauthorized_messages_are_silent_but_acknowledged(self):
        other_bot = event(6)
        other_bot["message"]["from"]["is_bot"] = True
        blocked = [
            event(1, sender=9, chat=9), event(2, chat=9), event(3, kind="group"),
            event(4, text=None), event(5, text="   "), other_bot,
            {"update_id": 7, "edited_message": event()["message"]},
        ]
        api = Mock(side_effect=[blocked, KeyboardInterrupt])
        ledger = Mock()
        with self.assertRaises(KeyboardInterrupt):
            bot.poll(api, ledger, {7})
        ledger.handle.assert_not_called()
        self.assertEqual(api.call_count, 2)
        self.assertEqual(api.call_args.kwargs["offset"], 8)

    def test_replayed_command_does_not_send_another_reply(self):
        api = Mock(side_effect=[[event()], {}, [event()], KeyboardInterrupt])
        ledger = Mock()
        ledger.handle.side_effect = ["ok", ""]
        with self.assertRaises(KeyboardInterrupt):
            bot.poll(api, ledger, {7})
        self.assertEqual(ledger.handle.call_args_list, [call(11, 7, "/help")] * 2)
        sends = [c for c in api.call_args_list if c.args == ("sendMessage",)]
        self.assertEqual(len(sends), 1)
        self.assertEqual(sends[0].kwargs["chat_id"], 7)
        self.assertTrue(sends[0].kwargs["protect_content"])

    def test_ledger_failure_stops_before_acknowledgement(self):
        api = Mock(return_value=[event()])
        ledger = Mock()
        ledger.handle.side_effect = RuntimeError
        with self.assertRaises(RuntimeError):
            bot.poll(api, ledger, {7})
        self.assertEqual(api.call_count, 1)

    @patch("telegram_bot.time.sleep")
    def test_retries_poll_with_same_offset(self, sleep):
        api = Mock(side_effect=[[event()], bot.TelegramError(429, 8),
                                bot.TelegramError(503), KeyboardInterrupt])
        ledger = Mock()
        ledger.handle.return_value = ""
        with self.assertRaises(KeyboardInterrupt):
            bot.poll(api, ledger, {7})
        self.assertEqual(sleep.call_args_list, [call(8), call(2)])
        self.assertTrue(all(c.kwargs["offset"] == 12 for c in api.call_args_list[1:]))
        ledger.handle.assert_called_once()

    @patch("telegram_bot.time.sleep")
    def test_reply_retry_and_length(self, sleep):
        api = Mock(side_effect=[bot.TelegramError(429, 3), {}, {}, {}, {}])
        bot.send_reply(api, 7, "😀" * 10000)
        sleep.assert_called_once_with(3)
        self.assertEqual(api.call_count, 5)
        for sent in api.call_args_list:
            self.assertLessEqual(len(sent.kwargs["text"].encode("utf-16-le")), 8192)

    @patch("telegram_bot.build_opener")
    def test_http_error_does_not_expose_request_or_body(self, build):
        api = bot.Telegram("11:fixture_only")
        build.return_value.open.side_effect = HTTPError(
            "https://example.invalid/fixture_only", 429, "fixture_only", {},
            io.BytesIO(b'{"parameters":{"retry_after":9},"description":"fixture_only"}'),
        )
        with self.assertRaises(bot.TelegramError) as caught:
            api("getUpdates")
        self.assertEqual(caught.exception.delay, 9)
        self.assertNotIn("fixture_only", str(caught.exception))

    def test_poll_stops_on_conflict(self):
        api = Mock(side_effect=bot.TelegramError(409))
        with self.assertRaises(bot.TelegramError):
            bot.poll(api, Mock(), {7})
        self.assertEqual(api.call_count, 1)
