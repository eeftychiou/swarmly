"""Acceptance tests for #1039: cards keep their buttons through flood control."""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from swarmly.state import approvals as approvals_mod
from swarmly.state import keys as K
from swarmly.telegram import admin_inbox as inbox_links
from swarmly.telegram import topic_cards as cards_mod
from tests.aio import run
from tests.test_state_store import Clock as StoreClock, FakeGroup
from tests.test_swarm_projects import _make_store_channel
from tests.test_telegram_channel import GROUP
from tests.test_topic_cards import flatten

REPO = "o/r"
HOME = GROUP
INBOX = 50
TOPIC = 60
KINDS = (cards_mod.SUGGESTION, cards_mod.GENERAL, cards_mod.MONITOR, cards_mod.BACKLOG,
         cards_mod.APPROVAL, cards_mod.CHOICE, cards_mod.OWED, cards_mod.MOVE,
         cards_mod.MOVE_PICK, cards_mod.DUPLICATES, cards_mod.TOPIC_PICK,
         cards_mod.ARCHIVED)


class CardBot:
    """A fake Telegram bot on the channel clock, with optional card-send flood refusals."""

    def __init__(self, clock) -> None:
        self.clock = clock
        self.sent = []
        self.edits = []
        self.deleted = []
        self.next_id = 500
        self.flood_cards = 0
        self.card_gate = None

    async def send_message(self, **kwargs):
        await asyncio.sleep(0)
        if kwargs.get("reply_markup") is not None and self.card_gate is not None:
            started, release = self.card_gate
            self.card_gate = None
            started.set()
            await release.wait()
        if kwargs.get("reply_markup") is not None and self.flood_cards > 0:
            self.flood_cards -= 1
            from aiogram.exceptions import TelegramRetryAfter
            raise TelegramRetryAfter(method=None, message="Too Many Requests",
                                     retry_after=60)
        self.next_id += 1
        self.sent.append({
            "id": self.next_id,
            "text": str(kwargs.get("text") or ""),
            "reply_markup": kwargs.get("reply_markup"),
            "kwargs": kwargs,
        })
        return SimpleNamespace(message_id=self.next_id, date=self.clock())

    async def edit_message_text(self, **kwargs):
        await asyncio.sleep(0)
        self.edits.append(kwargs)
        return SimpleNamespace(message_id=kwargs.get("message_id"))

    async def edit_message_reply_markup(self, **kwargs):
        await asyncio.sleep(0)
        self.edits.append(kwargs)
        return SimpleNamespace(message_id=kwargs.get("message_id"))

    async def delete_message(self, **kwargs):
        await asyncio.sleep(0)
        self.deleted.append((int(kwargs.get("chat_id") or 0),
                             int(kwargs.get("message_id") or 0)))
        return True


class CardResendTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.clock = StoreClock()
        self.group = FakeGroup(self.clock)
        self.channel, self.bot = self.make_channel()

    def make_channel(self):
        channel = _make_store_channel(
            tmp_dir=Path(self._tmp.name), alias="Hermes", bot_name="HermesBot",
            group=self.group,
            projects={"app": {"repo": REPO, "topics": [80, 81],
                              "members": {"Hermes": {"roles": ["coordinator"]}}}},
            workspace={"root": self._tmp.name}, fake_add_clone=False)
        channel.config.limits.admin_inbox_topic_id = INBOX
        channel.config.limits.min_seconds_between_messages = 0
        channel._sender = None
        bot = CardBot(lambda: channel._clock())
        channel.bot = bot
        return channel, bot

    def _approval_card(self, card_id="card1", number=12):
        return cards_mod.Card(
            id=card_id, kind=cards_mod.APPROVAL, chat_id=GROUP, thread_id=TOPIC,
            title="New items", items=[f"#{number} Fix login (issue)"],
            repo=REPO, project="app", text="New GitHub items:", created_at=1.0)

    def _card_of_kind(self, kind: str):
        return cards_mod.Card(
            id=f"kind-{kind}", kind=kind, chat_id=GROUP, thread_id=TOPIC,
            title="Title", project="app", items=[f"#{12} Fix (issue)"],
            text="body", repo=REPO, ref=f"{REPO}#12", projects=["Home"],
            move_choices=["81"], target_title="Home", target_chat_id=GROUP,
            target_thread_id=81, source_chat_id=GROUP, source_thread_id=TOPIC,
            source_text="source",
            dupes=[{"key": "k", "ref": f"{REPO}#12", "label": "#12 Fix (issue)",
                    "topics": [{"id": 81, "title": "Home"}]}],
            item_results={"0": {"topic_id": 82, "title": "Old", "reason": "done"}},
            created_at=1.0)

    async def _create(self, card):
        self.channel._topic_cards[card.id] = card
        self.channel._save_topic_cards()
        await self.channel._send_topic_card(card, self.channel._topic_card_text(card))
        self.channel._save_topic_cards()
        await self.channel._sync_card_inbox_link(card)

    def test_one_retry_after_then_success_posts_one_card_with_buttons(self):
        async def go():
            await self.channel.state_link.store.start()
            self.bot.flood_cards = 1
            card = self._approval_card()
            await self._create(card)
            return card
        card = run(go())
        cards = [m for m in self.bot.sent if m["reply_markup"] is not None]
        self.assertEqual(len(cards), 1)
        self.assertTrue(cards[0]["reply_markup"])
        self.assertFalse([m for m in self.bot.sent
                          if "buttons could not be delivered" in m["text"]])
        self.assertEqual(card.message_id, cards[0]["id"])

    def test_flood_beyond_limit_resends_once_on_a_later_beat_and_after_restart(self):
        async def go():
            await self.channel.state_link.store.start()
            self.bot.flood_cards = 6
            card = self._approval_card()
            await self._create(card)
            self.assertIsNone(card.message_id)
            fallback = [m for m in self.bot.sent
                        if "buttons could not be delivered" in m["text"]]
            self.assertEqual(len(fallback), 1)
            self.bot.flood_cards = 0
            await self.channel.state_link.beat()
            return card, fallback[0]["id"]
        card, fallback_id = run(go())
        self.assertIsNotNone(card.message_id)
        cards = [m for m in self.bot.sent if m["reply_markup"] is not None]
        self.assertEqual(len(cards), 1)
        self.assertEqual(cards[0]["id"], card.message_id)
        rec = self.channel._inbox_links.get(inbox_links.card_action(card.id))
        self.assertIsNotNone(rec)
        self.assertEqual(rec.get("target_message_id"), card.message_id)
        self.assertIn(str(card.message_id), str(rec.get("text") or ""))
        removed = (HOME, fallback_id) in self.bot.deleted or any(
            edit.get("message_id") == fallback_id
            and "replace" in str(edit.get("text") or "").lower()
            for edit in self.bot.edits)
        self.assertTrue(removed, "the text-only fallback was left in place")

        async def again():
            await self.channel.state_link.beat()
        run(again())
        self.assertEqual(len([m for m in self.bot.sent
                              if m["reply_markup"] is not None]), 1)

        second, bot2 = self.make_channel()

        async def restart():
            await second.state_link.store.start()
            await second.state_link.beat()
        run(restart())
        self.assertEqual([m for m in bot2.sent if m["reply_markup"] is not None], [])

    def test_items_approved_or_dismissed_in_the_meantime_get_no_late_card(self):
        async def go():
            await self.channel.state_link.store.start()
            self.bot.flood_cards = 12
            approved = self._approval_card("approved-card", number=12)
            dismissed = self._approval_card("dismissed-card", number=13)
            await self._create(approved)
            await self._create(dismissed)
            self.assertTrue(await self.channel.state_link.approve_item(
                REPO, 12, by="admin:1", source="card"))
            self.assertTrue(await self.channel.state_link.deny_item(
                REPO, 13, by="admin:1", source="card"))
            self.bot.flood_cards = 0
            await self.channel.state_link.beat()
            return approved, dismissed
        approved, dismissed = run(go())
        self.assertIsNone(approved.message_id)
        self.assertIsNone(dismissed.message_id)
        self.assertEqual([m for m in self.bot.sent
                          if m["reply_markup"] is not None], [])

    def test_a_beat_during_an_in_flight_card_send_does_not_duplicate_it(self):
        async def go():
            await self.channel.state_link.store.start()
            started, release = asyncio.Event(), asyncio.Event()
            self.bot.card_gate = (started, release)
            card = self._approval_card("in-flight-card")
            sending = asyncio.ensure_future(self._create(card))
            await started.wait()
            await self.channel.state_link.beat()
            release.set()
            await sending
            return card
        card = run(go())
        cards = [m for m in self.bot.sent if m["reply_markup"] is not None]
        self.assertEqual(len(cards), 1)
        self.assertEqual(card.message_id, cards[0]["id"])

    def test_a_partially_decided_multi_item_card_is_posted_for_open_items_only(self):
        async def go():
            await self.channel.state_link.store.start()
            card = self._approval_card("multi-card")
            card.items = ["#12 Fix login (issue)", "#13 Second item (issue)"]
            self.channel._topic_cards[card.id] = card
            self.channel._save_topic_cards()
            self.assertTrue(await self.channel.state_link.approve_item(
                REPO, 12, by="admin:1", source="card"))
            await self.channel.state_link.beat()
            return card
        card = run(go())
        self.assertIsNotNone(card.message_id)
        cards = [m for m in self.bot.sent if m["reply_markup"] is not None]
        self.assertEqual(len(cards), 1)
        labels = [label for label, _data in flatten(cards[0]["reply_markup"])]
        self.assertTrue(any("#13" in str(label) for label in labels), labels)
        self.assertFalse(any("#12" in str(label) for label in labels), labels)

    def test_a_superseded_home_card_is_not_reposted_and_is_retired(self):
        async def go():
            store = self.channel.state_link.store
            await store.start()
            card = self._approval_card("superseded-card")
            card.home_coordination = True
            card.owner = "Hermes"
            self.channel._topic_cards[card.id] = card
            self.channel._save_topic_cards()
            await store.write(K.home_card(card.id), {
                "id": card.id, "project": "app", "repo": REPO,
                "chat_id": GROUP, "thread_id": TOPIC, "title": card.title,
                "items": list(card.items), "state": "superseded",
                "owner": "Hermes", "created_at": 1.0, "updated_at": 2.0,
            })
            await store.refresh()
            await self.channel.state_link.beat()
            return card
        card = run(go())
        self.assertEqual([m for m in self.bot.sent if m["reply_markup"] is not None], [])
        self.assertFalse(card.is_open)
        self.assertEqual(card.state, cards_mod.HANDLED)

    def test_every_card_kind_without_a_message_id_is_posted_with_buttons_on_the_beat(self):
        async def go():
            await self.channel.state_link.store.start()
            cards = [self._card_of_kind(kind) for kind in KINDS]
            for card in cards:
                self.channel._topic_cards[card.id] = card
            self.channel._save_topic_cards()
            await self.channel.state_link.beat()
            return cards
        cards = run(go())
        posted = [m for m in self.bot.sent if m["reply_markup"] is not None]
        self.assertEqual(len(posted), len(KINDS))
        for card in cards:
            self.assertIsNotNone(card.message_id, card.kind)
        self.assertEqual(len({card.message_id for card in cards}), len(KINDS))


if __name__ == "__main__":
    unittest.main()
