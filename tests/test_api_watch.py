"""Telegram poll/send observability (#704, first slice of #678): no behaviour change.

The aiogram request middleware must never alter a call, must log one WARNING line for each
RetryAfter/Conflict with host, PID, process start and a token fingerprint (never the token),
and must count successful calls by method/topic/kind and failed calls by method/error class
in rolling one-hour buckets kept for 24 hours. /status shows the measured line.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import socket
import sys
import tempfile
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from tests.test_telegram_channel import ADMIN_ID, GROUP, event, make_channel, make_config, run

TOKEN = "987654:AAFk9QzX7LmN2pQrStUvWxYz0123456789"
HOST = "host-a"


class Clock:
    def __init__(self, moment=1000.0):
        self.t = float(moment)

    def __call__(self):
        return self.t


@contextlib.contextmanager
def warnings_from_api_watch():
    logger = logging.getLogger("swarmly.telegram.api_watch")
    records = []

    class Capture(logging.Handler):
        def emit(self, record):
            records.append(record)

    handler = Capture()
    previous = logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.WARNING)
    try:
        yield records
    finally:
        logger.removeHandler(handler)
        logger.setLevel(previous)


def status_label_counts(line, section):
    """The (label, count) pairs listed in one section, e.g. topics [('dm', 1), ...]."""
    marker = section + " ("
    if marker not in line:
        return []
    listed = line.split(marker, 1)[1].split(")", 1)[0]
    pairs = []
    for entry in listed.split(" · "):
        if not entry:
            continue
        label, _, count = entry.rpartition(" ")
        pairs.append((label, int(count)) if label and count.isdigit() else (entry, None))
    return pairs


def fingerprint_matches_of(records):
    out = []
    for record in records:
        message = record.getMessage()
        fields = dict(part.split("=", 1) for part in message.split() if "=" in part)
        out.append(fields)
    return out


class ApiWatchCase:
    def watch(self, clock=None, **kwargs):
        from swarmly.telegram.api_watch import ApiWatch
        options = dict(alias="Desk", token=TOKEN, clock=clock or Clock(),
                       hostname=HOST, pid=4321, started_at=900.0, polling_timeout=10.0)
        options.update(kwargs)
        return ApiWatch(**options)

    def call(self, watch, method, *, result=None, error=None, bot_token=TOKEN, make_result=None):
        async def make_request(bot, called_method):
            self.assertIs(called_method, method)
            if error is not None:
                raise error
            return result if make_result is None else make_result()
        return asyncio.run(watch(make_request, SimpleNamespace(token=bot_token), method))

    def assert_no_token(self, text, token=TOKEN):
        self.assertNotIn(token, text)
        for start in range(0, max(0, len(token) - 7)):
            self.assertNotIn(token[start:start + 8], text)



class WatchTests(ApiWatchCase, unittest.TestCase):

    def test_a_retry_after_on_get_updates_logs_one_warning_with_fields(self):
        from aiogram.exceptions import TelegramRetryAfter
        from aiogram.methods import GetUpdates
        from swarmly.telegram import api_watch
        clock = Clock(1000.0)
        watch = self.watch(clock)
        error = TelegramRetryAfter(method=GetUpdates(), message=f"Flood {TOKEN}",
                                   retry_after=7)
        with warnings_from_api_watch() as records:
            with self.assertRaises(TelegramRetryAfter) as caught:
                self.call(watch, GetUpdates(), error=error)
        self.assertIs(caught.exception, error)
        self.assertEqual(len(records), 1)
        record = records[0]
        self.assertEqual(record.levelno, logging.WARNING)
        message = record.getMessage()
        for field in ("method=getUpdates", "error=TelegramRetryAfter", "retry_after=7",
                      f"host={HOST}", "pid=4321", "started=", "alias=Desk",
                      "poll_timeout=10", "getupdates_gap=",
                      "fingerprint=" + api_watch.token_fingerprint(TOKEN)):
            self.assertIn(field, message)
        self.assertEqual(len(api_watch.token_fingerprint(TOKEN)), 8)
        formatted = logging.Formatter().format(record)
        self.assert_no_token(formatted)

    def test_a_conflict_logs_one_warning_with_fields_and_no_token(self):
        from aiogram.exceptions import TelegramConflictError
        from aiogram.methods import GetUpdates
        from swarmly.telegram import api_watch
        watch = self.watch()
        error = TelegramConflictError(
            method=GetUpdates(), message="Conflict: terminated by other getUpdates request")
        with warnings_from_api_watch() as records:
            with self.assertRaises(TelegramConflictError) as caught:
                self.call(watch, GetUpdates(), error=error)
        self.assertIs(caught.exception, error)
        self.assertEqual(len(records), 1)
        message = records[0].getMessage()
        self.assertIn("method=getUpdates", message)
        self.assertIn("error=TelegramConflictError", message)
        self.assertIn("retry_after=none", message)
        self.assertIn("fingerprint=" + api_watch.token_fingerprint(TOKEN), message)
        self.assert_no_token(logging.Formatter().format(records[0]))

    def test_the_gap_is_seconds_since_the_previous_getupdates_returned(self):
        from aiogram.exceptions import TelegramRetryAfter
        from aiogram.methods import GetUpdates
        clock = Clock(1000.0)
        watch = self.watch(clock)
        sentinel = object()
        self.assertIs(self.call(watch, GetUpdates(), result=sentinel), sentinel)
        clock.t = 1005.0
        error = TelegramRetryAfter(method=GetUpdates(), message="slow down", retry_after=2)
        with warnings_from_api_watch() as records:
            with self.assertRaises(TelegramRetryAfter):
                self.call(watch, GetUpdates(), error=error)
        self.assertIn("getupdates_gap=5.00s", records[0].getMessage())

    def test_a_foreign_exception_named_like_a_watch_error_does_not_warn(self):
        from aiogram.methods import SendMessage
        class TelegramRetryAfter(Exception):
            pass
        watch = self.watch(Clock(1000.0))
        error = TelegramRetryAfter("not aiogram's class")
        with warnings_from_api_watch() as records:
            with self.assertRaises(TelegramRetryAfter):
                self.call(watch, SendMessage(chat_id=-100, text="x"), error=error)
        self.assertEqual(records, [])
        self.assertEqual(watch.failures(now=1000.0),
                         {("sendMessage", "TelegramRetryAfter"): 1})

    def test_a_successful_call_returns_the_result_object_unchanged(self):
        from aiogram.methods import SendMessage
        sentinel = object()
        result = self.call(self.watch(), SendMessage(chat_id=-100, text="hi"), result=sentinel)
        self.assertIs(result, sentinel)

    def test_a_non_watch_error_is_reraised_and_counted_without_a_warning(self):
        from aiogram.methods import SendMessage
        clock = Clock(1000.0)
        watch = self.watch(clock)
        error = ValueError("boom")
        with warnings_from_api_watch() as records:
            with self.assertRaises(ValueError) as caught:
                self.call(watch, SendMessage(chat_id=-100, text="hi"), error=error)
        self.assertIs(caught.exception, error)
        self.assertEqual(records, [])
        self.assertEqual(watch.failures(now=1000.0), {("sendMessage", "ValueError"): 1})

    def test_duplicate_pollers_show_two_pids_and_one_fingerprint(self):
        from aiogram.exceptions import TelegramRetryAfter
        from aiogram.methods import GetUpdates
        from swarmly.telegram import api_watch
        one = self.watch(Clock(1000.0), hostname="host-a", pid=101)
        two = self.watch(Clock(1000.0), hostname="host-b", pid=202)
        error = TelegramRetryAfter(method=GetUpdates(), message="flood", retry_after=5)
        with warnings_from_api_watch() as records:
            for watch in (one, two):
                with self.assertRaises(TelegramRetryAfter):
                    self.call(watch, GetUpdates(), error=error)
        self.assertEqual(len(records), 2)
        fields = fingerprint_matches_of(records)
        self.assertEqual({row["pid"] for row in fields}, {"101", "202"})
        self.assertEqual({row["host"] for row in fields}, {"host-a", "host-b"})
        self.assertEqual({row["fingerprint"] for row in fields},
                         {api_watch.token_fingerprint(TOKEN)})


class CountingTests(ApiWatchCase, unittest.TestCase):
    def test_calls_are_counted_by_method_topic_and_kind(self):
        from aiogram.methods import SendMessage, GetUpdates
        from swarmly.telegram import api_watch
        clock = Clock(1000.0)
        watch = self.watch(clock)
        method_a = SendMessage(chat_id=-100, text="a", message_thread_id=307)
        method_b = SendMessage(chat_id=-100, text="b", message_thread_id=308)
        self.call(watch, method_a, result=object())
        with api_watch.call_kind("reply"):
            self.call(watch, method_a, result=object())
        self.call(watch, method_b, result=object())
        self.call(watch, GetUpdates(), result=object())
        calls = watch.calls(now=1000.0)
        self.assertEqual(calls[("sendMessage", -100, 307)], 2)
        self.assertEqual(calls[("sendMessage", -100, 308)], 1)
        self.assertEqual(calls[("getUpdates", None, None)], 1)
        line = watch.status_line(now=1000.0)
        self.assertIn("api since 00:00Z: 4 calls", line)
        self.assertNotIn("api 1h", line)
        self.assertIn("sendMessage 3", line)
        self.assertIn("getUpdates 1", line)
        self.assertIn("topics (", line)
        self.assertIn("tg-307 2", line)
        self.assertIn("tg-308 1", line)
        self.assertIn("kinds (", line)
        self.assertIn("reply 1", line)
        self.assertIn("other 3", line)
        self.assertIn("429s 0", line)
        self.assertIn("conflicts 0", line)
        self.assertNotIn(TOKEN, line)

    def test_failures_are_counted_by_method_and_error_class(self):
        from aiogram.exceptions import TelegramRetryAfter, TelegramConflictError
        from aiogram.methods import GetUpdates, SendMessage
        clock = Clock(1000.0)
        watch = self.watch(clock)
        with warnings_from_api_watch():
            with self.assertRaises(TelegramRetryAfter):
                self.call(watch, GetUpdates(), error=TelegramRetryAfter(
                    method=GetUpdates(), message="flood", retry_after=5))
            with self.assertRaises(TelegramConflictError):
                self.call(watch, GetUpdates(), error=TelegramConflictError(
                    method=GetUpdates(), message="conflict"))
            with self.assertRaises(RuntimeError):
                self.call(watch, SendMessage(chat_id=-100, text="x"),
                          error=RuntimeError("oops"))
        failures = watch.failures(now=1000.0)
        self.assertEqual(failures[("getUpdates", "TelegramRetryAfter")], 1)
        self.assertEqual(failures[("getUpdates", "TelegramConflictError")], 1)
        self.assertEqual(failures[("sendMessage", "RuntimeError")], 1)
        line = watch.status_line(now=1000.0)
        self.assertIn("429s 1", line)
        self.assertIn("conflicts 1", line)
        self.assertIn("errors 1", line)

    def test_the_status_window_names_the_clock_hour_not_a_rolling_hour(self):
        import datetime
        from aiogram.methods import SendMessage
        clock = Clock(datetime.datetime(2026, 1, 1, 10, 59,
                                        tzinfo=datetime.timezone.utc).timestamp())
        watch = self.watch(clock)
        self.call(watch, SendMessage(chat_id=-100, text="before the hour"), result=object())
        clock.t = datetime.datetime(2026, 1, 1, 11, 1,
                                   tzinfo=datetime.timezone.utc).timestamp()
        self.call(watch, SendMessage(chat_id=-100, text="after the hour"), result=object())
        line = watch.status_line(now=clock.t)
        self.assertIn("api since 11:00Z: 1 calls", line)
        self.assertNotIn("2 calls", line)
        self.assertNotIn("api 1h", line)

    def test_topics_label_a_dm_and_general_separately(self):
        from aiogram.methods import SendMessage
        watch = self.watch(Clock(1000.0))
        self.call(watch, SendMessage(chat_id=42, text="dm"), result=object())
        self.call(watch, SendMessage(chat_id=-100, text="general"), result=object())
        self.call(watch, SendMessage(chat_id=-100, text="topic", message_thread_id=7),
                  result=object())
        line = watch.status_line(now=1000.0)
        self.assertIn("dm 1", line)
        self.assertIn("general 1", line)
        self.assertIn("tg-7 1", line)

    def test_a_chat_id_of_minus_one_is_not_a_dm(self):
        from aiogram.methods import SendMessage
        watch = self.watch(Clock(1000.0))
        self.call(watch, SendMessage(chat_id=-1, text="group boundary"), result=object())
        self.call(watch, SendMessage(chat_id=-1, text="topic boundary", message_thread_id=7),
                  result=object())
        line = watch.status_line(now=1000.0)
        topics = status_label_counts(line, "topics")
        self.assertIn(("general", 1), topics)
        self.assertIn(("tg-7", 1), topics)
        self.assertNotIn("dm", [label for label, _count in topics])

    def test_a_label_that_merely_contains_dm_is_not_the_dm_label(self):
        line = ("api since 00:00Z: 2 calls (sendMessage 2), "
                "topics (admin 1 · general 1), kinds (other 2), 429s 0, conflicts 0")
        topics = status_label_counts(line, "topics")
        self.assertIn(("admin", 1), topics)
        self.assertIn(("general", 1), topics)
        self.assertNotIn("dm", [label for label, _count in topics])

    def test_empty_status_line_says_no_calls_yet(self):
        watch = self.watch(Clock(1000.0))
        self.assertEqual(watch.status_line(now=1000.0), "api since 00:00Z: no calls yet")

    def test_hour_buckets_are_kept_for_24_hours_and_then_dropped(self):
        from aiogram.methods import SendMessage
        clock = Clock(1_800_000_000.0)
        watch = self.watch(clock)
        method = SendMessage(chat_id=-100, text="x", message_thread_id=1)
        self.call(watch, method, result=object())
        first_hour = int(clock.t // 3600) * 3600
        self.assertEqual(list(watch.buckets().keys()), [first_hour])
        clock.t += 23 * 3600
        self.call(watch, method, result=object())
        second_hour = int(clock.t // 3600) * 3600
        self.assertEqual(len(watch.buckets()), 2)
        clock.t += 1 * 3600                      # exactly 24 h after the first call
        buckets = watch.buckets()
        self.assertNotIn(first_hour, buckets)
        self.assertIn(second_hour, buckets)
        self.assertEqual(watch.calls(now=clock.t), {})
        clock.t += 24 * 3600                     # 48 h after the first call
        self.assertEqual(watch.buckets(), {})
        self.assertEqual(watch.status_line(now=clock.t), "api since 08:00Z: no calls yet")


class KindLabelTests(ApiWatchCase, unittest.TestCase):
    def test_state_link_posts_are_labelled_state(self):
        from swarmly.telegram import api_watch
        from swarmly.telegram.state_link import ChannelIO
        io = ChannelIO.__new__(ChannelIO)
        seen = []

        async def fake_call(method, **kwargs):
            seen.append(api_watch.current_kind())
            return object()

        io._call = fake_call
        run(io._post(lambda **kwargs: kwargs, 1, 2))
        self.assertEqual(seen, ["state"])

    def test_channel_pulse_and_control_posts_are_labelled(self):
        from swarmly.telegram import api_watch
        channel = make_channel()
        channel._sender = None
        seen = []

        async def fake_send(text, *args, **kwargs):
            seen.append(api_watch.current_kind())
            return 1 if kwargs.get("return_message_id") else (text, None)

        channel.send = fake_send

        async def no_topic():
            return None

        channel._ensure_pulse_topic = no_topic
        channel._pulse_message = lambda: None
        channel.bot = SimpleNamespace(
            edit_message_text=mock.AsyncMock(), delete_message=mock.AsyncMock())
        run(channel._publish_pulse_line("STATUS PULSE"))
        run(channel._post_control_note("note"))
        self.assertEqual(seen, ["pulse", "control"])

    def test_desk_pulse_and_control_posts_are_labelled(self):
        from swarmly.telegram import api_watch
        from swarmly.telegram.desk.app import DeskApp
        from swarmly.telegram.desk.config import DeskConfig
        from tests.test_desk import FakeBot, FakeDispatcher, HOME
        desk = {"name": "SwarmDeskBot", "bot_token": "1:x",
                "home_channel_id": HOME, "admin_user_id": 42}
        app = DeskApp(DeskConfig.from_dict({"desk": desk}), bot=FakeBot(),
                      dispatcher=FakeDispatcher(), serve_page=False)
        seen = []

        async def fake_send(**kwargs):
            seen.append(api_watch.current_kind())

        app.bot.send_message = fake_send
        run(app.publish_pulse(now=1000.0))
        run(app._post_control_note("note"))
        self.assertEqual(seen, ["pulse", "control"])

    def test_state_link_unpin_is_labelled_state(self):
        from swarmly.telegram import api_watch
        from swarmly.telegram.state_link import ChannelIO
        seen = []

        class Bot:
            async def unpin_chat_message(self, **kwargs):
                seen.append(api_watch.current_kind())

        async def pulse_topic():
            return 7

        channel = SimpleNamespace(
            config=SimpleNamespace(identity=SimpleNamespace(home_channel_id=-100)),
            bot=Bot(), _ensure_pulse_topic=pulse_topic)
        run(ChannelIO(channel).unpin(42))
        self.assertEqual(seen, ["state"])

    def test_state_link_pin_is_labelled_state(self):
        from swarmly.telegram import api_watch
        from swarmly.telegram.state_link import ChannelIO
        seen = []

        class Bot:
            async def pin_chat_message(self, **kwargs):
                seen.append(api_watch.current_kind())

        async def pulse_topic():
            return 7

        channel = SimpleNamespace(
            config=SimpleNamespace(identity=SimpleNamespace(home_channel_id=-100)),
            bot=Bot(), _ensure_pulse_topic=pulse_topic)
        run(ChannelIO(channel).pin(42))
        self.assertEqual(seen, ["state"])

    def test_channel_pulse_edit_is_labelled_pulse(self):
        from swarmly.telegram import api_watch
        channel = make_channel(make_config(limits={"heartbeat_style": "edit"}))
        channel._sender = None
        seen = []

        async def fake_edit(**kwargs):
            seen.append(api_watch.current_kind())

        async def no_topic():
            return None

        channel._ensure_pulse_topic = no_topic
        channel._pulse_message = lambda: (GROUP, None, 55)
        channel.bot = SimpleNamespace(edit_message_text=fake_edit,
                                      delete_message=mock.AsyncMock())
        run(channel._publish_pulse_line("STATUS PULSE"))
        self.assertEqual(seen, ["pulse"])

    def test_channel_pulse_delete_is_labelled_pulse(self):
        from swarmly.telegram import api_watch
        channel = make_channel(make_config(limits={"heartbeat_style": "repost"}))
        channel._sender = None
        seen = []

        async def fake_send(text, *args, **kwargs):
            return 99 if kwargs.get("return_message_id") else (text, None)

        async def no_topic():
            return None

        async def fake_delete(**kwargs):
            seen.append(api_watch.current_kind())

        channel.send = fake_send
        channel._ensure_pulse_topic = no_topic
        channel._pulse_message = lambda: (GROUP, None, 55)
        channel.bot = SimpleNamespace(edit_message_text=mock.AsyncMock(),
                                      delete_message=fake_delete)
        run(channel._publish_pulse_line("STATUS PULSE"))
        self.assertEqual(seen, ["pulse"])

    def test_channel_control_picker_is_labelled_control(self):
        from swarmly.telegram import api_watch
        channel = make_channel()
        seen = []

        class Bot:
            async def send_message(self, **kwargs):
                seen.append(api_watch.current_kind())
                return SimpleNamespace(message_id=1)

        channel.bot = Bot()
        channel._note_control_post = lambda *args, **kwargs: None
        run(channel._offer_picker("bot.effort"))
        self.assertEqual(seen, ["control"])

    def test_channel_control_confirm_is_labelled_control(self):
        from swarmly.telegram import api_watch
        channel = make_channel()
        seen = []

        class Bot:
            async def send_message(self, **kwargs):
                seen.append(api_watch.current_kind())
                return SimpleNamespace(message_id=1)

        channel.bot = Bot()
        channel._note_control_post = lambda *args, **kwargs: None
        decision = SimpleNamespace(action="bot.pause", code="ab12", value="",
                                   text="Confirm?")
        run(channel._offer_confirm(decision))
        self.assertEqual(seen, ["control"])

    def test_a_channel_reply_is_labelled_reply(self):
        from swarmly.telegram import api_watch
        channel = make_channel()
        channel._sender = None
        seen = []

        class Bot:
            async def send_message(self, **kwargs):
                seen.append(api_watch.current_kind())
                return SimpleNamespace(message_id=1)

        channel.bot = Bot()
        run(channel.handle_event(
            event("@HermesBot hello", author_id=ADMIN_ID, username="alice", is_bot=False)))
        self.assertEqual(seen, ["reply"])


class RegistrationTests(ApiWatchCase, unittest.TestCase):
    def test_install_is_idempotent_per_bot_and_separate_across_bots(self):
        from swarmly.telegram import api_watch

        class Manager:
            def __init__(self):
                self.items = []

            def register(self, middleware):
                self.items.append(middleware)
                return middleware

            def __iter__(self):
                return iter(self.items)

        bot = SimpleNamespace(token=TOKEN, session=SimpleNamespace(middleware=Manager()))
        other = SimpleNamespace(token=TOKEN, session=SimpleNamespace(middleware=Manager()))
        first = api_watch.install(bot, alias="Desk", token=TOKEN, pid=1, hostname=HOST,
                                  started_at=1.0)
        again = api_watch.install(bot, alias="Desk", token=TOKEN, pid=1, hostname=HOST,
                                  started_at=1.0)
        self.assertIs(first, again)
        self.assertEqual(len(bot.session.middleware.items), 1)
        self.assertIs(api_watch.install(other, alias="Worker", token=TOKEN),
                      other.session.middleware.items[0])
        self.assertEqual(len(other.session.middleware.items), 1)
        self.assertEqual(len(bot.session.middleware.items), 1)

    def test_install_uses_aiogram_request_middleware_manager(self):
        from aiogram.client.session.middlewares.base import BaseRequestMiddleware
        from aiogram.client.session.middlewares.manager import RequestMiddlewareManager
        from swarmly.telegram import api_watch
        manager = RequestMiddlewareManager()
        bot = SimpleNamespace(token=TOKEN, session=SimpleNamespace(middleware=manager))
        watch = api_watch.install(bot, alias="Desk", token=TOKEN, pid=1, hostname=HOST,
                                  started_at=1.0)
        self.assertIsInstance(watch, BaseRequestMiddleware)
        self.assertEqual(len(manager), 1)
        self.assertIs(api_watch.install(bot, alias="Desk"), watch)
        self.assertEqual(len(manager), 1)

    def test_install_resolves_the_watch_registered_under_the_alias(self):
        from swarmly.telegram import api_watch

        class Manager:
            def __init__(self):
                self.items = []

            def register(self, middleware):
                self.items.append(middleware)
                return middleware

            def __iter__(self):
                return iter(self.items)

        manager = Manager()
        first = api_watch.ApiWatch(alias="First")
        second = api_watch.ApiWatch(alias="Second")
        api_watch._register(manager, first)
        api_watch._register(manager, second)
        bot = SimpleNamespace(token=TOKEN, session=SimpleNamespace(middleware=manager))
        self.assertIs(api_watch.install(bot, alias="Second", watch=first), second)

    def test_the_channel_start_registers_the_watch_once_across_a_restart(self):
        from swarmly.telegram import api_watch
        from tests.test_telegram_channel import make_channel
        manager = SimpleNamespace(items=[])
        manager.register = lambda middleware: manager.items.append(middleware) or middleware
        manager.__iter__ = lambda: iter(manager.items)
        session = SimpleNamespace(middleware=manager, close=mock.AsyncMock())

        class FakeBot:
            def __init__(self, token=None, default=None):
                self.token = token
                self.session = session

            async def get_me(self):
                return types.SimpleNamespace(username="HermesBot")

            async def send_message(self, **kwargs):
                return types.SimpleNamespace(message_id=1)

            async def close(self):
                return None

        async def noop(*args, **kwargs):
            return None

        dispatcher = types.SimpleNamespace(
            message=types.SimpleNamespace(register=lambda *a, **k: None),
            edited_message=types.SimpleNamespace(register=lambda *a, **k: None),
            start_polling=noop, stop_polling=noop)
        fake_client = types.ModuleType("aiogram.client")
        fake_default = types.ModuleType("aiogram.client.default")
        fake_default.DefaultBotProperties = lambda **kwargs: types.SimpleNamespace(**kwargs)
        fake_client.default = fake_default
        fake_exceptions = types.ModuleType("aiogram.exceptions")
        fake_exceptions.TelegramRetryAfter = type("TelegramRetryAfter", (Exception,), {})
        fake_aiogram = types.ModuleType("aiogram")
        fake_aiogram.Bot = FakeBot
        fake_aiogram.Dispatcher = lambda: dispatcher
        fake_aiogram.client = fake_client
        fake_aiogram.exceptions = fake_exceptions
        channel = make_channel()

        async def sender(payload, reply_to_message_id=None):
            return payload

        channel._sender = sender

        async def start_twice():
            for _ in range(2):
                await channel.start()
                for task in (channel._reply_task, channel._ack_task, channel._bus_task):
                    if task is not None:
                        task.cancel()

        with mock.patch.dict(sys.modules, {
                "aiogram": fake_aiogram,
                "aiogram.client": fake_client,
                "aiogram.client.default": fake_default,
                "aiogram.exceptions": fake_exceptions}):
            run(start_twice())
        self.assertEqual(len(manager.items), 1)
        self.assertIsInstance(manager.items[0], api_watch.ApiWatch)
        self.assertEqual(manager.items[0].alias, "Hermes")

    def test_the_desk_registers_the_watch_once_and_shows_its_status(self):
        from swarmly.telegram.desk.app import DeskApp
        from swarmly.telegram.desk.config import DeskConfig
        from tests.test_desk import FakeBot, FakeDispatcher, HOME

        manager = SimpleNamespace(items=[])
        manager.register = lambda middleware: manager.items.append(middleware) or middleware
        manager.__iter__ = lambda: iter(manager.items)

        class DeskBot(FakeBot):
            def __init__(self):
                super().__init__()
                self.token = "123:desk-token"
                self.session = SimpleNamespace(middleware=manager, close=mock.AsyncMock())

        with tempfile.TemporaryDirectory() as tmp:
            config = DeskConfig.from_dict({"desk": {
                "name": "SwarmDeskBot", "bot_token": "123:desk-token",
                "home_channel_id": HOME, "admin_user_id": 42, "state_dir": tmp}})
            bot = DeskBot()
            app = DeskApp(config, bot=bot, dispatcher=FakeDispatcher(), serve_page=False)
            run(app.start())
            try:
                run(app.start())
            finally:
                run(app.stop())
            self.assertEqual(len(manager.items), 1)
            self.assertIn("api since ", app.api_line())
            self.assertIn(": no calls yet", app.api_line())
            run(app.on_message(SimpleNamespace(
                message_id=5, chat=SimpleNamespace(id=HOME),
                from_user=SimpleNamespace(id=42), text="/status@SwarmDeskBot")))
            self.assertTrue(bot.sent)
            self.assertIn("STATUS SwarmDeskBot", bot.sent[-1]["text"])
            self.assertIn("api since ", bot.sent[-1]["text"])
            self.assertIn(": no calls yet", bot.sent[-1]["text"])

    def test_status_shows_the_counted_line_and_empty_before_start(self):
        from aiogram.methods import SendMessage
        from swarmly.telegram import api_watch
        channel = make_channel()
        self.assertIn("api: no calls yet", channel._status_line(None))
        watch = api_watch.ApiWatch(alias="Hermes", token=TOKEN, clock=Clock(1000.0),
                                   hostname=HOST, pid=1, started_at=1.0)
        self.call(watch, SendMessage(chat_id=GROUP, text="x", message_thread_id=7),
                  result=object())
        channel._api_watch = watch
        line = channel._status_line(None)
        self.assertIn("api since 00:00Z: 1 calls", line)
        self.assertIn("sendMessage 1", line)
        self.assertIn("tg-7 1", line)
        status = channel._command_reply("status", event("/status@HermesBot"))
        self.assertIn("api since 00:00Z: 1 calls", status)


if __name__ == "__main__":
    unittest.main()
