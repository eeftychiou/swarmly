"""Acceptance tests for #1143: status line escaped-length fit and General fallback parse."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from swarmly.telegram import topic_cards as cards_mod
from swarmly.telegram.channel import TopicGone
from swarmly.telegram.presence import Pulse
from swarmly.telegram.wire import utf16_length
from tests.aio import run
from tests.test_presence import live_channel
from tests.test_telegram_channel import GROUP

NOW = 1_800_000_000.0
REPO = "org/app"


class RecordingBot:
    def __init__(self, *, fail_topic: bool = False, fail_edit: str = ""):
        self.sent = []
        self.edits = []
        self.deleted = []
        self.failed_topics = []
        self.fail_topic = fail_topic
        self.fail_edit = fail_edit
        self.next_id = 500

    async def send_message(self, **kwargs):
        if self.fail_topic and kwargs.get("message_thread_id") is not None:
            self.failed_topics.append(kwargs.get("message_thread_id"))
            raise TopicGone("thread deleted")
        self.sent.append(kwargs)
        self.next_id += 1
        return SimpleNamespace(message_id=self.next_id)

    async def edit_message_text(self, **kwargs):
        if self.fail_edit:
            raise RuntimeError(self.fail_edit)
        self.edits.append(kwargs)
        return SimpleNamespace(message_id=kwargs.get("message_id"))

    async def delete_message(self, **kwargs):
        self.deleted.append(kwargs)
        return None


def _channel(*, bot=None, topic_id=0, style=None, existing=False):
    kwargs = {"heartbeat_topic_id": topic_id}
    if style is not None:
        kwargs["heartbeat_style"] = style
    channel = live_channel(**kwargs)
    state = tempfile.TemporaryDirectory()
    channel._test_state_tmp = state
    channel.config.state.dir = state.name
    channel.config.source_path = Path(state.name) / "config.yaml"
    channel.presence_clock = lambda: NOW
    channel._wall = lambda: NOW
    channel._clock = lambda: NOW
    channel.bot = bot or RecordingBot()
    channel._sender = None
    channel._pulse_message = (lambda: (GROUP, topic_id or None, 55)) if existing \
        else (lambda: None)
    channel._save_topic_cards = lambda: None
    channel.owed_item_reader = lambda _repo, _label: "open"
    return channel


def _add_escaped_cards(channel, count=40):
    for index in range(count):
        title = ("&" * 80 + "<" * 40) + f" card {index}"
        card = cards_mod.Card(
            id=f"c{index:02d}", kind=cards_mod.MONITOR, chat_id=GROUP,
            message_id=100 + index, title=title, repo=REPO,
            items=[f"#{index + 1} Open item (issue)"], text=title,
            created_at=2000.0 + index)
        channel._topic_cards[card.id] = card


def _parse_pulse(text):
    header = text.splitlines()[0] if text else ""
    if "STATUS to=* intent=PULSE" not in header:
        raise AssertionError(f"not a STATUS PULSE line: {header!r}")
    body = text.split("\n\n", 1)[1] if "\n\n" in text else ""
    return Pulse.from_dict(json.loads(body))


class EscapedFitTests(unittest.TestCase):
    def test_titles_full_of_amp_and_lt_stay_one_message_under_4096_and_parse(self):
        channel = _channel(style="repost")
        _add_escaped_cards(channel, 40)
        run(channel._heartbeat_tick(now=NOW))
        self.assertEqual(len(channel.bot.sent), 1,
                         f"the escaped status line was split into {len(channel.bot.sent)} "
                         "messages")
        text = channel.bot.sent[0]["text"]
        self.assertLessEqual(utf16_length(text), 4096,
                             "the HTML-escaped status line exceeded one message")
        try:
            payload = _parse_pulse(text)
        except Exception as exc:             # noqa: BLE001 - the parse is the assertion
            self.fail(f"escaped status line did not parse: {exc}: {text[:200]!r}")
        status = payload.status or {}
        rows = status.get("pending_approvals") or []
        self.assertGreater(len(rows), 0, "the escaped fit kept no pending rows")
        self.assertEqual(status.get("pending_approvals_total"), 40)


class EscapedEditFitTests(unittest.TestCase):
    def test_edit_style_fits_on_plain_text_length_not_escaped_length(self):
        edit_ch = _channel(topic_id=42, style="edit", existing=True)
        _add_escaped_cards(edit_ch, 40)
        run(edit_ch._heartbeat_tick(now=NOW))
        self.assertEqual(len(edit_ch.bot.edits), 1, edit_ch.bot.edits)
        edit_text = edit_ch.bot.edits[0]["text"]
        self.assertLessEqual(utf16_length(edit_text), 4096)
        edit_payload = _parse_pulse(edit_text)
        edit_rows = (edit_payload.status or {}).get("pending_approvals") or []
        self.assertGreater(len(edit_rows), 0)

        post_ch = _channel(topic_id=42, style="repost")
        _add_escaped_cards(post_ch, 40)
        run(post_ch._heartbeat_tick(now=NOW))
        self.assertEqual(len(post_ch.bot.sent), 1)
        post_payload = _parse_pulse(post_ch.bot.sent[0]["text"])
        post_rows = (post_payload.status or {}).get("pending_approvals") or []
        self.assertGreater(len(edit_rows), len(post_rows),
                           "the plain-text edit path did not keep more rows than the "
                           "HTML-escaped post path")


    def test_failed_edit_falls_back_to_one_escaped_message_that_parses(self):
        bot = RecordingBot(fail_edit="Bad Request: message to edit not found")
        channel = _channel(bot=bot, topic_id=42, style="edit", existing=True)
        _add_escaped_cards(channel, 40)
        run(channel._heartbeat_tick(now=NOW))
        self.assertEqual(len(bot.sent), 1,
                         f"edit fallback sent {len(bot.sent)} messages")
        text = bot.sent[0]["text"]
        self.assertLessEqual(utf16_length(text), 4096,
                             "the edit-fallback post exceeded one message after escaping")
        try:
            payload = _parse_pulse(text)
        except Exception as exc:             # noqa: BLE001 - the parse is the assertion
            self.fail(f"edit-fallback post did not parse as a status line: {exc}: "
                      f"{text[:240]!r}")
        rows = (payload.status or {}).get("pending_approvals") or []
        self.assertGreater(len(rows), 0)

    def test_edit_fit_reapplied_when_pulse_moves_to_a_new_topic(self):
        class TopicBot(RecordingBot):
            async def create_forum_topic(self, chat_id, name):
                return SimpleNamespace(message_thread_id=777)

        bot = TopicBot()
        channel = _channel(bot=bot, topic_id=0, style="edit", existing=True)
        channel.is_coordinator = lambda *args, **kwargs: True
        channel.is_named_coordinator = lambda *args, **kwargs: True
        _add_escaped_cards(channel, 40)
        run(channel._heartbeat_tick(now=NOW))
        self.assertEqual(len(bot.sent), 1, bot.sent)
        self.assertEqual(bot.sent[0].get("message_thread_id"), 777)
        text = bot.sent[0]["text"]
        self.assertLessEqual(utf16_length(text), 4096,
                             "the new-topic post exceeded one message after escaping")
        try:
            payload = _parse_pulse(text)
        except Exception as exc:             # noqa: BLE001 - the parse is the assertion
            self.fail(f"new-topic post did not parse as a status line: {exc}: "
                      f"{text[:240]!r}")
        self.assertGreater(len((payload.status or {}).get("pending_approvals") or []), 0)


class GeneralFallbackTests(unittest.TestCase):
    def test_pulse_topic_missing_General_fallback_still_parses(self):
        bot = RecordingBot(fail_topic=True)
        channel = _channel(bot=bot, topic_id=42, style="repost")
        card = cards_mod.Card(
            id="c01", kind=cards_mod.MONITOR, chat_id=GROUP, message_id=101,
            title="Old card", repo=REPO, items=["#1 Open item (issue)"],
            text="Old card", created_at=2000.0)
        channel._topic_cards[card.id] = card
        run(channel._heartbeat_tick(now=NOW))
        self.assertTrue(bot.failed_topics, "the pulse topic was not tried")
        self.assertTrue(bot.sent, "no fallback post landed in General")
        text = bot.sent[0]["text"]
        try:
            payload = _parse_pulse(text)
        except Exception as exc:             # noqa: BLE001 - the parse is the assertion
            self.fail(f"General fallback did not parse as a status line: {exc}: "
                      f"{text[:240]!r}")
        self.assertEqual(payload.alias, "Hermes")
        self.assertEqual(len(bot.sent), 1,
                         "the General fallback posted extra messages for a machine line")

    def test_non_pulse_envelope_moved_to_general_keeps_the_topic_note(self):
        bot = RecordingBot(fail_topic=True)
        channel = _channel(bot=bot, topic_id=42, style="repost")
        line = "[A2A v1.1] NOTE to=* intent=FYI\n\nhello"
        run(channel._send_with_retry(line, None, chat_id=GROUP, thread_id=42))
        self.assertTrue(bot.sent, "the NON-pulse envelope did not fall back to General")
        text = bot.sent[0]["text"]
        self.assertIn("meant for topic #42", text,
                      "a non-pulse envelope lost its General topic note")


if __name__ == "__main__":
    unittest.main()
