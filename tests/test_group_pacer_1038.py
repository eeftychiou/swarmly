"""Acceptance tests for #1038 slice 3: one shared group pacer for a bot's posts."""

from __future__ import annotations

import asyncio
import unittest
from types import SimpleNamespace

from swarmly.state import keys as K
from swarmly.state.telegram_store import TelegramStore
from swarmly.telegram import topic_cards as cards_mod
from swarmly.telegram.channel import GROUP_MESSAGES_PER_MINUTE
from swarmly.telegram.state_link import ChannelIO
from tests.aio import run
from tests.test_telegram_channel import GROUP, make_channel, make_config
from tests.test_topics import VirtualClock, most_in_a_minute


class Flood(Exception):
    def __init__(self, retry_after: float) -> None:
        super().__init__(f"retry after {retry_after}")
        self.retry_after = retry_after


class RecordingBot:
    """A fake Telegram bot on a virtual clock, recording every group post it accepts."""

    def __init__(self, clock: VirtualClock) -> None:
        self.clock = clock
        self.calls = []
        self.next_id = 100
        self.flood_once = None

    def _record(self, kind: str, **kwargs):
        self.next_id += 1
        self.calls.append({"at": self.clock.now(), "kind": kind, "kwargs": kwargs})
        return SimpleNamespace(message_id=self.next_id, date=self.clock.now())

    async def send_message(self, **kwargs):
        await asyncio.sleep(0)
        if self.flood_once is not None:
            wait, self.flood_once = self.flood_once, None
            raise Flood(wait)
        return self._record("send", **kwargs)

    async def edit_message_text(self, **kwargs):
        await asyncio.sleep(0)
        return self._record("edit", **kwargs)

    async def edit_message_reply_markup(self, **kwargs):
        await asyncio.sleep(0)
        return self._record("markup", **kwargs)

    async def send_document(self, **kwargs):
        await asyncio.sleep(0)
        return self._record("document", **kwargs)

    async def pin_chat_message(self, **kwargs):
        await asyncio.sleep(0)
        return self._record("pin", **kwargs)

    async def unpin_chat_message(self, **kwargs):
        await asyncio.sleep(0)
        return self._record("unpin", **kwargs)

    async def get_chat(self, chat_id=None, **kwargs):
        await asyncio.sleep(0)
        return SimpleNamespace(pinned_message=None)


class GroupPacerTests(unittest.TestCase):
    def _setup(self):
        clock = VirtualClock()
        channel = make_channel(make_config(limits={
            "max_parallel_turns": 1, "min_seconds_between_messages": 0,
            "max_messages_per_minute": GROUP_MESSAGES_PER_MINUTE,
        }), clock=clock.now, sleeper=clock.sleep)
        channel._sender = None
        bot = RecordingBot(clock)
        channel.bot = bot

        async def pulse_topic():
            return 12
        channel._ensure_pulse_topic = pulse_topic
        store = TelegramStore("Hermes", ChannelIO(channel), clock=clock.now)
        store.CONFIRM_SECONDS = 0.0
        return clock, channel, bot, store

    def test_state_posts_cards_and_replies_share_one_group_window(self):
        clock, channel, bot, store = self._setup()

        async def go():
            await store.start()
            for i in range(10):
                await channel.send(f"reply {i}", chat_id=GROUP)
            for i in range(5):
                await store.write(K.agent("Hermes", f"w{i}"), {"i": i})
            card = cards_mod.Card(id="c1", kind=cards_mod.SUGGESTION, chat_id=GROUP,
                                  title="card", project="app")
            await channel._send_topic_card(card, "card body")
            await channel._send_topic_card(
                cards_mod.Card(id="c2", kind=cards_mod.SUGGESTION, chat_id=GROUP,
                               title="card 2", project="app"), "card body 2")
            await channel._edit_topic_card(card, "edited card")
            await channel.send("one more", chat_id=GROUP)
        run(clock.drive(go()))
        self.assertEqual(len(bot.calls), 19)
        times = [call["at"] for call in bot.calls]
        self.assertLessEqual(most_in_a_minute(times), GROUP_MESSAGES_PER_MINUTE)
        self.assertGreaterEqual(times[-1] - times[0], 60.0)

    def test_with_bulk_writes_waiting_a_card_and_lease_renewal_go_first(self):
        clock, channel, bot, store = self._setup()

        async def go():
            await store.start()
            await store.claim_lease(10 ** 6, confirm=False)   # one post in the window
            for i in range(GROUP_MESSAGES_PER_MINUTE - 1):
                await channel.send(f"fill {i}", chat_id=GROUP)
            self.assertEqual(len(bot.calls), GROUP_MESSAGES_PER_MINUTE)
            bulk = asyncio.ensure_future(
                store.write(K.agent("Hermes", "bulk"), {"bulk": True}))
            for _ in range(10):
                await asyncio.sleep(0)
            self.assertFalse(bulk.done(), "the bulk write was not waiting for the window")
            card = cards_mod.Card(id="c3", kind=cards_mod.SUGGESTION, chat_id=GROUP,
                                  title="approval", project="app")
            card_task = asyncio.ensure_future(
                channel._send_topic_card(card, "approval card"))
            lease = asyncio.ensure_future(store.claim_lease(10 ** 6, confirm=False))
            await asyncio.gather(bulk, card_task, lease)
        run(clock.drive(go()))

        def kind(call):
            text = str(call["kwargs"].get("text") or "")
            if "approval card" in text:
                return "card"
            if "ref=lease" in text:
                return "lease"
            if "ref=agent/hermes/bulk" in text:
                return "bulk"
            return "other"
        after = [kind(call) for call in bot.calls[GROUP_MESSAGES_PER_MINUTE:]]
        self.assertEqual(sorted(after[:2]), ["card", "lease"], after)
        self.assertEqual(after[2:], ["bulk"], after)

    def test_with_a_full_window_the_lease_write_goes_before_a_waiting_status_post(self):
        clock, channel, bot, store = self._setup()

        async def go():
            await store.start()
            await store.claim_lease(10 ** 6, confirm=False)   # one post in the window
            for i in range(GROUP_MESSAGES_PER_MINUTE - 1):
                await channel.send(f"fill {i}", chat_id=GROUP)
            self.assertEqual(len(bot.calls), GROUP_MESSAGES_PER_MINUTE)

            status = asyncio.ensure_future(channel.send("status update", chat_id=GROUP))
            for _ in range(100):
                if channel._group_pacer._waiters:
                    break
                await asyncio.sleep(0)
            self.assertEqual(len(channel._group_pacer._waiters), 1,
                             "the status post did not reach the pacer")
            lease = asyncio.ensure_future(store.write(
                K.lease("app"), {"holder": "Hermes", "term": 1, "ttl": 600.0,
                                 "project": "app"}, confirm=False))
            await asyncio.gather(status, lease)
        run(clock.drive(go()))

        def kind(call):
            text = str(call["kwargs"].get("text") or "")
            if "status update" in text:
                return "status"
            if "ref=lease/app" in text:
                return "lease"
            return "other"
        after = [kind(call) for call in bot.calls[GROUP_MESSAGES_PER_MINUTE:]]
        self.assertEqual(after[:2], ["lease", "status"], after)

    def test_a_flood_wait_from_a_state_post_holds_a_channel_reply(self):
        clock, channel, bot, store = self._setup()

        async def go():
            await store.start()
            bot.flood_once = 9
            state = asyncio.ensure_future(
                store.write(K.agent("Hermes", "flood"), {"x": 1}))
            for _ in range(10):
                await asyncio.sleep(0)
            self.assertFalse(state.done())
            reply = asyncio.ensure_future(channel.send("reply after flood", chat_id=GROUP))
            await asyncio.gather(state, reply)
        run(clock.drive(go()))
        self.assertEqual(len(bot.calls), 2)
        self.assertGreaterEqual(min(call["at"] for call in bot.calls), 1009.0)


if __name__ == "__main__":
    unittest.main()
