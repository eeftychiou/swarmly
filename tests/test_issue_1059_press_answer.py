"""Acceptance tests for #1059 (S1 of #1145): button presses answered at once.

A press must be answered before any paced post or store write, a double press on an
item still being recorded must only say so, and a failed recording must be shown to the
admin on the card or a notice because the first answer can no longer carry it.
"""

from __future__ import annotations

import asyncio
import tempfile
import types
import unittest

from swarmly.state import approvals as approvals_mod
from swarmly.telegram import topic_cards as cards_mod
from swarmly.telegram.group_pacer import GroupPacer
from tests.aio import run
from tests.test_issue_approval_cards_971 import REPO, TOPIC, make_env
from tests.test_topic_cards import callback, flatten
from tests.test_telegram_channel import ADMIN_ID, GROUP, make_channel, make_config
from tests.test_control_center import FakeBot
from tests.test_topics_button_1022 import (TopicsButtonCase, TokenScripted,
                                           buttons, work)

async def _post_card(channel, numbers):
    project = channel.effective_projects()["app"]
    await channel.post_monitoring_card(
        project=project, kind="approval",
        items=[f"#{n} Item {n} (issue)" for n in numbers],
        text=f"{len(numbers)} new GitHub items in app ({REPO}) need approval.",
        repo=REPO, chat_id=GROUP, thread_id=TOPIC)
    return channel.bot.sent[-1]


def _button(markup, label_part):
    for label, data in flatten(markup):
        if label_part.lower() in str(label).lower():
            return label, data
    return None


def _full_pacer(channel, when=1000.0):
    """A pacer with its window already full; the first paced call blocks on *release*."""
    entered = asyncio.Event()
    release = asyncio.Event()

    async def sleep(seconds):
        entered.set()
        await release.wait()

    pacer = GroupPacer(clock=lambda: when, sleep=sleep, limit=1, gap=0.0)
    return pacer, entered, release


class PressAnswerTests(unittest.IsolatedAsyncioTestCase):
    async def test_press_answered_before_first_paced_call_with_full_pacer_window(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel, _watcher, _client, adapter, _group = await make_env(tmp)
            card = await _post_card(channel, [630])
            _label, approve = _button(card["reply_markup"], "Approve #630")
            pacer, entered, release = _full_pacer(channel)
            await pacer.acquire()                       # the group window is full
            channel._group_pacer = pacer
            cb, answered = callback(approve)
            task = asyncio.create_task(channel._on_aiogram_callback(cb))
            try:
                await asyncio.wait_for(entered.wait(), 2)
                self.assertTrue(
                    answered and "recording your approval" in answered[0].lower(),
                    f"the press was not answered before the first paced call: {answered}")
                self.assertEqual(channel.bot.edits, [],
                                 "a paced card edit ran before the press was answered")
            finally:
                release.set()
                await asyncio.wait_for(task, 5)
            self.assertTrue(approvals_mod.is_approved(
                channel.state_link.store, REPO, 630))
            self.assertEqual(len(adapter.prompts), 1)

    async def test_three_presses_on_three_items_all_answered_at_once_and_recorded(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel, _watcher, _client, _adapter, _group = await make_env(tmp)
            card = await _post_card(channel, [641, 642, 643])
            presses = []
            for number in (641, 642, 643):
                _label, data = _button(card["reply_markup"], f"Approve #{number}")
                cb, answered = callback(data)
                presses.append((number, cb, answered))
            pacer, entered, release = _full_pacer(channel)
            await pacer.acquire()
            channel._group_pacer = pacer
            tasks = [asyncio.create_task(channel._on_aiogram_callback(cb))
                     for _n, cb, _a in presses]
            try:
                await asyncio.wait_for(entered.wait(), 2)
                for _ in range(50):
                    if all(answered for _n, _cb, answered in presses):
                        break
                    await asyncio.sleep(0)
                for number, _cb, answered in presses:
                    self.assertTrue(
                        answered and "recording your approval" in answered[0].lower(),
                        f"#{number} was not answered at once: {answered}")
            finally:
                release.set()
                await asyncio.wait_for(asyncio.gather(*tasks), 5)
            for number, _cb, answered in presses:
                self.assertTrue(approvals_mod.is_approved(
                    channel.state_link.store, REPO, number),
                    f"#{number} was not recorded")
                self.assertEqual(len(answered), 1)

    async def test_double_press_records_one_approval(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel, _watcher, _client, _adapter, _group = await make_env(tmp)
            card = await _post_card(channel, [651])
            _label, approve = _button(card["reply_markup"], "Approve #651")
            calls = []
            original = channel.state_link.approve_items

            async def counting(items, **kwargs):
                calls.append(list(items))
                return await original(items, **kwargs)

            channel.state_link.approve_items = counting
            pacer, entered, release = _full_pacer(channel)
            await pacer.acquire()
            channel._group_pacer = pacer
            first_cb, first_answered = callback(approve)
            second_cb, second_answered = callback(approve)
            first = asyncio.create_task(channel._on_aiogram_callback(first_cb))
            second = None
            try:
                await asyncio.wait_for(entered.wait(), 2)
                second = asyncio.create_task(channel._on_aiogram_callback(second_cb))
                for _ in range(50):
                    if second_answered and second.done():
                        break
                    await asyncio.sleep(0)
                self.assertTrue(
                    second_answered
                    and "already being recorded" in second_answered[0].lower(),
                    f"the second press was not told it is already being recorded: "
                    f"{second_answered}")
                self.assertTrue(second.done(),
                                "the second press did more work than answering")
                self.assertEqual(channel.bot.edits, [],
                                 "the second press ran a paced card edit")
                self.assertTrue(first_answered, "the first press was not answered")
            finally:
                release.set()
                if second is not None:
                    await asyncio.wait_for(asyncio.gather(first, second), 5)
                else:
                    await asyncio.wait_for(first, 5)
            self.assertEqual(len(calls), 1, f"the double press recorded twice: {calls}")
            self.assertTrue(approvals_mod.is_approved(
                channel.state_link.store, REPO, 651))

    async def test_approve_all_failed_store_write_is_shown_to_the_admin(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel, _watcher, _client, _adapter, _group = await make_env(tmp)
            await _post_card(channel, [671, 672])
            card = next(c for c in channel._topic_cards.values()
                        if c.kind == cards_mod.APPROVAL)

            async def failing_write_many(items, **kwargs):
                raise RuntimeError("the store refused the write")

            channel.state_link.store.write_many = failing_write_many
            data = cards_mod.callback_data("approve_all", card.id)
            cb, answered = callback(data)
            await channel._on_aiogram_callback(cb)
            self.assertTrue(answered, "the press was not answered")
            self.assertIn("recording your approval", answered[0].lower())
            shown = [str(edit.get("text") or "") for edit in channel.bot.edits]
            shown += [str(text) for text, _kw in channel.captured]
            self.assertTrue(any("could not record" in text.lower() for text in shown),
                            f"the failed recording was not shown to the admin: {shown}")
            for number in (671, 672):
                self.assertFalse(approvals_mod.is_approved(
                    channel.state_link.store, REPO, number))

    async def test_failed_recording_is_shown_on_the_card_for_each_approval_action(self):
        for action in ("approve", "dismiss", "approve_all"):
            with self.subTest(action=action), tempfile.TemporaryDirectory() as tmp:
                channel, _watcher, _client, _adapter, _group = await make_env(tmp)
                await _post_card(channel, [681, 682])
                card = next(c for c in channel._topic_cards.values()
                            if c.kind == cards_mod.APPROVAL)

                async def failing_write_many(items, **kwargs):
                    raise RuntimeError("the store refused the write")

                async def failing_write(key, value, **kwargs):
                    raise RuntimeError("the store refused the write")

                channel.state_link.store.write_many = failing_write_many
                channel.state_link.store.write = failing_write
                data = cards_mod.callback_data(action, card.id, "0")
                reply = await channel.handle_topic_card_press(data, ADMIN_ID)
                self.assertIn("could not record", reply.lower())
                shown = [str(edit.get("text") or "") for edit in channel.bot.edits]
                shown += [str(text) for text, _kw in channel.captured]
                self.assertTrue(any("could not record" in text.lower()
                                    for text in shown),
                                f"{action}: failure not shown: {shown}")
                for number in (681, 682):
                    self.assertFalse(approvals_mod.is_approved(
                        channel.state_link.store, REPO, number))

    async def test_failed_store_write_is_shown_to_the_admin(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel, _watcher, _client, _adapter, _group = await make_env(tmp)
            card = await _post_card(channel, [661])
            _label, approve = _button(card["reply_markup"], "Approve #661")

            async def failing_write_many(items, **kwargs):
                raise RuntimeError("the store refused the write")

            channel.state_link.store.write_many = failing_write_many
            cb, answered = callback(approve)
            await channel._on_aiogram_callback(cb)
            self.assertTrue(answered, "the press was not answered")
            self.assertIn("recording your approval", answered[0].lower())
            shown = [str(edit.get("text") or "") for edit in channel.bot.edits]
            shown += [str(text) for text, _kw in channel.captured]
            self.assertTrue(any("could not record" in text.lower() for text in shown),
                            f"the failed recording was not shown to the admin: {shown}")
            self.assertFalse(approvals_mod.is_approved(
                channel.state_link.store, REPO, 661))


class DashboardOrderTests(unittest.TestCase):
    def test_dashboard_press_answered_before_first_paced_call(self):
        channel = make_channel(make_config(
            control={"chat_id": -1001234567890, "topic_id": 307}))
        channel.control_round = lambda: None
        channel.bot = FakeBot()

        async def go():
            pacer, entered, release = _full_pacer(channel)
            await pacer.acquire()
            channel._group_pacer = pacer
            answered = []

            async def answer(text=""):
                answered.append(text)

            cb = types.SimpleNamespace(
                data="ctl:bot.pause",
                from_user=types.SimpleNamespace(id=ADMIN_ID), answer=answer)
            task = asyncio.create_task(channel._on_aiogram_callback(cb))
            try:
                await asyncio.wait_for(entered.wait(), 2)
                self.assertEqual(answered, ["Pause done."],
                                 f"the dashboard press was not answered at once: {answered}")
            finally:
                release.set()
                await asyncio.wait_for(task, 5)
                pending = [t for t in getattr(channel, "_self_tasks", set())
                           if not t.done()]
                if pending:
                    await asyncio.gather(*pending)

        run(go())


class TopicsButtonOrderTests(TopicsButtonCase):
    def test_topics_press_answered_before_first_paced_call(self):
        home = self.make_channel("Hermes", adapter=TokenScripted())
        self.start(home)

        async def go():
            await self._ready(home, [
                {"topic_id": 80, "title": "Home", "last_activity": self.clock()},
                {"topic_id": 81, "title": "Login fixes", "links": [work(12)]},
            ])
            await home.state_link.beat(now=self.clock())
            await self.drain(home)
            board = await self._board(home, thread_id=80)
            self.assertIsNotNone(board, "no Topics button to press")
            data = next(data for label, data, _url in buttons(board["reply_markup"])
                        if "topics" in str(label).lower())
            pacer, entered, release = _full_pacer(home)
            await pacer.acquire()
            home._group_pacer = pacer
            answers = []

            async def answer(text=""):
                answers.append(text)

            cb = types.SimpleNamespace(
                data=data, from_user=types.SimpleNamespace(id=ADMIN_ID), answer=answer)
            task = asyncio.create_task(home._on_aiogram_callback(cb))
            try:
                await asyncio.wait_for(entered.wait(), 2)
                self.assertTrue(answers,
                                "the Topics press was not answered before the paced call")
            finally:
                release.set()
                await asyncio.wait_for(task, 5)

        run(go())


if __name__ == "__main__":
    unittest.main()
