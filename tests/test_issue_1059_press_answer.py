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
from swarmly.state import keys as K
from swarmly.telegram import topic_cards as cards_mod
from swarmly.telegram.group_pacer import GroupPacer
from tests.aio import run
from tests.test_issue_approval_cards_971 import REPO, TOPIC, make_env
from tests.test_topic_cards import (callback, channel_with, drain, flatten, ask)
from tests.test_topic_open import Scripted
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


    async def test_open_suggestion_card_keeps_link_in_one_edit(self):
        adapter = Scripted("NEW_TOPIC: research\nCompare the two APIs.",
                           "REPORT_BACK: done")
        channel, bot = channel_with(adapter)
        await channel.handle_event(
            ask("@HermesBot look into the APIs", thread_id=9400, message_id=7))
        await drain(channel)
        buttons = flatten(bot.sent[-1]["reply_markup"])
        cb, answered = callback(buttons[0][1])
        edits_before = len(bot.edits)
        await channel._on_aiogram_callback(cb)
        await drain(channel)
        self.assertTrue(answered and "opening the topic" in answered[0].lower(),
                        answered)
        self.assertEqual(len(bot.edits) - edits_before, 1,
                         f"the open press made extra card edits: {bot.edits}")
        self.assertIn("✅ Opened: https://t.me/c/", str(bot.edits[-1]["text"]))
        before = len(bot.edits)
        cb2, second = callback(buttons[0][1])
        await channel._on_aiogram_callback(cb2)
        self.assertTrue(second and "already opened" in second[0].lower(), second)
        self.assertEqual(len(bot.edits), before,
                         f"a second open press edited the finished card: {bot.edits}")

    async def test_exception_inside_press_releases_inflight_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel, _watcher, _client, _adapter, _group = await make_env(tmp)
            project = channel.effective_projects()["app"]
            project.home_coordination = True
            project.home_topic = None
            card = await _post_card(channel, [691])
            _label, approve = _button(card["reply_markup"], "Approve #691")

            async def boom(*args, **kwargs):
                raise RuntimeError("boom inside the press scope")

            channel._approve_item_for_topic = boom
            cb, answered = callback(approve)
            with self.assertRaises(RuntimeError):
                await channel._on_aiogram_callback(cb)
            self.assertTrue(answered, "the press was not answered before the failure")
            self.assertEqual(channel._presses_in_flight, set())

    async def test_retry_after_failed_recording_records_approval(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel, _watcher, _client, _adapter, _group = await make_env(tmp)
            card = await _post_card(channel, [692])
            _label, approve = _button(card["reply_markup"], "Approve #692")
            original = channel.state_link.store.write_many

            async def failing_write_many(items, **kwargs):
                raise RuntimeError("the store refused the write")

            channel.state_link.store.write_many = failing_write_many
            first_cb, first_answered = callback(approve)
            await channel._on_aiogram_callback(first_cb)
            self.assertTrue(first_answered, "the press was not answered")
            self.assertFalse(approvals_mod.is_approved(
                channel.state_link.store, REPO, 692))
            self.assertEqual(channel._presses_in_flight, set())
            channel.state_link.store.write_many = original
            second_cb, second_answered = callback(approve)
            await channel._on_aiogram_callback(second_cb)
            self.assertTrue(second_answered, "the retry was not answered")
            self.assertTrue(approvals_mod.is_approved(
                channel.state_link.store, REPO, 692))
            self.assertEqual(channel._presses_in_flight, set())

    async def test_double_press_on_approve_all_records_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel, _watcher, _client, _adapter, _group = await make_env(tmp)
            await _post_card(channel, [701, 702])
            card = next(c for c in channel._topic_cards.values()
                        if c.kind == cards_mod.APPROVAL)
            calls = []
            original = channel.state_link.approve_items

            async def counting(items, **kwargs):
                calls.append(list(items))
                return await original(items, **kwargs)

            channel.state_link.approve_items = counting
            data = cards_mod.callback_data("approve_all", card.id)
            pacer, entered, release = _full_pacer(channel)
            await pacer.acquire()
            channel._group_pacer = pacer
            first_cb, first_answered = callback(data)
            second_cb, second_answered = callback(data)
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
                    f"the second Approve all press was not told it is busy: "
                    f"{second_answered}")
                self.assertTrue(second.done(),
                                "the second Approve all press did more work")
                self.assertTrue(first_answered and "recording your approval" in
                                first_answered[0].lower(), first_answered)
            finally:
                release.set()
                if second is not None:
                    await asyncio.wait_for(asyncio.gather(first, second), 5)
                else:
                    await asyncio.wait_for(first, 5)
            recorded = sorted(item[1] for batch in calls for item in batch)
            self.assertEqual(recorded, [701, 702], calls)
            for number in (701, 702):
                self.assertTrue(approvals_mod.is_approved(
                    channel.state_link.store, REPO, number))

    async def test_approve_all_racing_item_press_records_each_item_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel, _watcher, _client, _adapter, _group = await make_env(tmp)
            await _post_card(channel, [711, 712])
            card = next(c for c in channel._topic_cards.values()
                        if c.kind == cards_mod.APPROVAL)
            calls = []
            original = channel.state_link.approve_items

            async def counting(items, **kwargs):
                calls.append(list(items))
                return await original(items, **kwargs)

            channel.state_link.approve_items = counting
            item_data = cards_mod.callback_data("approve", card.id, "0")
            all_data = cards_mod.callback_data("approve_all", card.id)
            pacer, entered, release = _full_pacer(channel)
            await pacer.acquire()
            channel._group_pacer = pacer
            item_cb, item_answered = callback(item_data)
            all_cb, all_answered = callback(all_data)
            item_task = asyncio.create_task(channel._on_aiogram_callback(item_cb))
            all_task = None
            try:
                await asyncio.wait_for(entered.wait(), 2)
                all_task = asyncio.create_task(channel._on_aiogram_callback(all_cb))
                for _ in range(50):
                    if all_answered:
                        break
                    await asyncio.sleep(0)
                self.assertTrue(item_answered and "recording your approval" in
                                item_answered[0].lower(), item_answered)
                self.assertTrue(all_answered and "recording your approval" in
                                all_answered[0].lower(), all_answered)
            finally:
                release.set()
                if all_task is not None:
                    await asyncio.wait_for(asyncio.gather(item_task, all_task), 5)
                else:
                    await asyncio.wait_for(item_task, 5)
            recorded = sorted(item[1] for batch in calls for item in batch)
            self.assertEqual(recorded, [711, 712], calls)
            for number in (711, 712):
                self.assertTrue(approvals_mod.is_approved(
                    channel.state_link.store, REPO, number))

    async def test_item_press_while_approve_all_in_flight_is_busy(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel, _watcher, _client, _adapter, _group = await make_env(tmp)
            await _post_card(channel, [721, 722])
            card = next(c for c in channel._topic_cards.values()
                        if c.kind == cards_mod.APPROVAL)
            calls = []
            original = channel.state_link.approve_items

            async def counting(items, **kwargs):
                calls.append(list(items))
                return await original(items, **kwargs)

            channel.state_link.approve_items = counting
            all_data = cards_mod.callback_data("approve_all", card.id)
            item_data = cards_mod.callback_data("approve", card.id, "0")
            pacer, entered, release = _full_pacer(channel)
            await pacer.acquire()
            channel._group_pacer = pacer
            all_cb, all_answered = callback(all_data)
            item_cb, item_answered = callback(item_data)
            all_task = asyncio.create_task(channel._on_aiogram_callback(all_cb))
            item_task = None
            try:
                await asyncio.wait_for(entered.wait(), 2)
                item_task = asyncio.create_task(
                    channel._on_aiogram_callback(item_cb))
                for _ in range(50):
                    if item_answered and item_task.done():
                        break
                    await asyncio.sleep(0)
                self.assertTrue(all_answered and "recording your approval" in
                                all_answered[0].lower(), all_answered)
                self.assertTrue(
                    item_answered
                    and "already being recorded" in item_answered[0].lower(),
                    f"the item press during Approve all was not told it is busy: "
                    f"{item_answered}")
                self.assertEqual(channel.bot.edits, [],
                                 "an item press during Approve all edited the card")
            finally:
                release.set()
                if item_task is not None:
                    await asyncio.wait_for(asyncio.gather(all_task, item_task), 5)
                else:
                    await asyncio.wait_for(all_task, 5)
            recorded = sorted(item[1] for batch in calls for item in batch)
            self.assertEqual(recorded, [721, 722], calls)

    async def test_general_dismiss_is_answered_by_the_handler_not_acked(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel, _watcher, _client, _adapter, _group = await make_env(tmp)
            card = cards_mod.Card(
                id="general1059", kind=cards_mod.GENERAL, chat_id=GROUP,
                thread_id=TOPIC, message_id=999, title="Pick a project",
                brief="Choose.", projects=["app"])
            channel._topic_cards[card.id] = card
            edits_before = len(channel.bot.edits)
            data = cards_mod.callback_data("dismiss", card.id)
            cb, answered = callback(data)
            await channel._on_aiogram_callback(cb)
            self.assertTrue(answered and "has no dismiss button" in
                            answered[0].lower(), answered)
            self.assertEqual(len(channel.bot.edits), edits_before,
                             f"a refused dismiss edited the card: {channel.bot.edits}")

    async def test_refusals_answered_before_held_card_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel, _watcher, _client, _adapter, _group = await make_env(tmp)
            opened = cards_mod.Card(
                id="opened1059", kind=cards_mod.SUGGESTION, chat_id=GROUP,
                thread_id=TOPIC, message_id=111, state=cards_mod.OPENED,
                opened_thread_id=42, title="already open", brief="b", project="app")
            appr = cards_mod.Card(
                id="appr1059", kind=cards_mod.APPROVAL, chat_id=GROUP,
                thread_id=TOPIC, message_id=112, repo=REPO,
                items=["#5 Handled item (issue)"], item_states={"0": "approved"},
                text="needs approval")
            owed = cards_mod.Card(
                id="owed1059", kind=cards_mod.OWED, chat_id=GROUP,
                thread_id=TOPIC, message_id=113, text="owed")
            for card in (opened, appr, owed):
                channel._topic_cards[card.id] = card
            channel._owed_refresh_last_at = channel._clock()
            edits_before = len(channel.bot.edits)
            await channel._topic_card_lock.acquire()
            cb_open, ans_open = callback(cards_mod.callback_data("open", opened.id))
            cb_item, ans_item = callback(
                cards_mod.callback_data("approve", appr.id, "0"))
            cb_owed, ans_owed = callback(
                cards_mod.callback_data("refresh", owed.id))
            tasks = [
                asyncio.create_task(channel._on_aiogram_callback(cb_open)),
                asyncio.create_task(channel._on_aiogram_callback(cb_item)),
                asyncio.create_task(channel._on_aiogram_callback(cb_owed)),
            ]
            try:
                for _ in range(50):
                    if ans_open and ans_item and ans_owed:
                        break
                    await asyncio.sleep(0)
                self.assertTrue(ans_open and "already opened" in ans_open[0].lower(),
                                f"opened-card refusal waited on the lock: {ans_open}")
                self.assertTrue(ans_item and "already handled" in ans_item[0].lower(),
                                f"handled-item refusal waited on the lock: {ans_item}")
                self.assertTrue(ans_owed and "please wait" in ans_owed[0].lower(),
                                f"cooldown refusal waited on the lock: {ans_owed}")
                self.assertTrue(all(task.done() for task in tasks),
                                "a refusal waited on the held card lock")
                self.assertEqual(len(channel.bot.edits), edits_before,
                                 f"a refusal edited the card: {channel.bot.edits}")
            finally:
                channel._topic_card_lock.release()
                await asyncio.wait_for(asyncio.gather(*tasks), 5)

    async def test_owed_refresh_refused_under_lock_adds_no_please_wait_edit(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel, _watcher, _client, _adapter, _group = await make_env(tmp)
            owed = cards_mod.Card(
                id="owed1150", kind=cards_mod.OWED, chat_id=GROUP,
                thread_id=TOPIC, message_id=113, text="owed")
            channel._topic_cards[owed.id] = owed
            channel._owed_refresh_last_at = 0.0
            await channel._topic_card_lock.acquire()
            cb, answered = callback(cards_mod.callback_data("refresh", owed.id))
            task = asyncio.create_task(channel._on_aiogram_callback(cb))
            try:
                for _ in range(20):
                    if answered:
                        break
                    await asyncio.sleep(0)
                self.assertTrue(answered and "refreshing" in answered[0].lower(),
                                f"the refresh press was not acked: {answered}")
                # A racing Refresh takes the cooldown while this one waits for the lock.
                channel._owed_refresh_last_at = channel._clock()
            finally:
                channel._topic_card_lock.release()
            await asyncio.wait_for(task, 5)
            shown = [str(edit.get("text") or "") for edit in channel.bot.edits]
            shown += [str(text) for text, _kw in channel.captured]
            self.assertFalse(any("please wait" in text.lower() for text in shown),
                             f"a refused refresh added a paced edit/notice: {shown}")
            self.assertEqual(channel.bot.edits, [],
                             f"the refused refresh edited the card: {channel.bot.edits}")

    async def test_double_refresh_on_owed_card_adds_no_please_wait_edit(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel, _watcher, _client, _adapter, _group = await make_env(tmp)
            owed = cards_mod.Card(
                id="owed1150b", kind=cards_mod.OWED, chat_id=GROUP,
                thread_id=TOPIC, message_id=114, text="owed")
            channel._topic_cards[owed.id] = owed
            channel._owed_refresh_last_at = 0.0
            await channel._topic_card_lock.acquire()
            cb1, ans1 = callback(cards_mod.callback_data("refresh", owed.id))
            cb2, ans2 = callback(cards_mod.callback_data("refresh", owed.id))
            tasks = [
                asyncio.create_task(channel._on_aiogram_callback(cb1)),
                asyncio.create_task(channel._on_aiogram_callback(cb2)),
            ]
            try:
                for _ in range(20):
                    if ans1 and ans2:
                        break
                    await asyncio.sleep(0)
                self.assertTrue(ans1 and ans2,
                                f"the Refresh presses were not both answered: "
                                f"{ans1} {ans2}")
            finally:
                channel._topic_card_lock.release()
            await asyncio.wait_for(asyncio.gather(*tasks), 5)
            shown = [str(edit.get("text") or "") for edit in channel.bot.edits]
            shown += [str(text) for text, _kw in channel.captured]
            self.assertEqual(len(channel.bot.edits), 1,
                             f"the double Refresh made extra edits: {channel.bot.edits}")
            self.assertFalse(any("please wait" in text.lower() for text in shown),
                             f"the double Refresh added please-wait text: {shown}")

    async def test_outcome_keyword_inside_quoted_title_does_not_add_edit(self):
        adapter = Scripted("NEW_TOPIC: Fix error handling\nCompare the two APIs.",
                           "REPORT_BACK: done")
        channel, bot = channel_with(adapter)
        await channel.handle_event(
            ask("@HermesBot look into it", thread_id=9400, message_id=7))
        await drain(channel)
        buttons = flatten(bot.sent[-1]["reply_markup"])
        cb, answered = callback(buttons[0][1])
        edits_before = len(bot.edits)
        await channel._on_aiogram_callback(cb)
        await drain(channel)
        self.assertTrue(answered, "the press was not answered")
        self.assertEqual(len(bot.edits) - edits_before, 1,
                         f"a quoted title keyword added an edit: {bot.edits}")
        self.assertIn("✅ Opened: https://t.me/c/", str(bot.edits[-1]["text"]))

    async def test_inbox_deleted_card_press_makes_no_edit_or_notice(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel, _watcher, _client, _adapter, _group = await make_env(tmp)
            deleted = []

            async def delete_message(**kwargs):
                deleted.append(kwargs)
                return True

            channel.bot.delete_message = delete_message
            channel._admin_inbox_thread_id = 50
            card = cards_mod.Card(
                id="inbox1059", kind=cards_mod.SUGGESTION, chat_id=GROUP,
                thread_id=50, message_id=500, title="Inbox card", brief="b",
                project="app")
            channel._topic_cards[card.id] = card
            edits_before = len(channel.bot.edits)
            sends_before = len(channel.captured)
            cb, answered = callback(
                cards_mod.callback_data("dismiss", card.id))
            await channel._on_aiogram_callback(cb)
            self.assertTrue(deleted, "the inbox card was not deleted")
            self.assertTrue(answered, "the press was not answered")
            self.assertEqual(len(channel.bot.edits), edits_before,
                             f"a deleted inbox card was edited: {channel.bot.edits}")
            new_sends = channel.captured[sends_before:]
            self.assertFalse(any("dismissed" in str(text).lower()
                                 for text, _kw in new_sends),
                             f"a notice was posted for a deleted inbox card: {new_sends}")

    async def test_live_approval_card_refusal_still_shows_outcome(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel, _watcher, _client, _adapter, _group = await make_env(tmp)
            project = channel.effective_projects()["app"]
            project.home_coordination = True
            await _post_card(channel, [731])
            card = next(c for c in channel._topic_cards.values()
                        if c.kind == cards_mod.APPROVAL)
            card.home_coordination = True
            await channel.state_link.store.write(K.home_card(card.id), {
                "id": card.id, "project": "app", "repo": REPO,
                "chat_id": card.chat_id, "thread_id": card.thread_id,
                "message_id": card.message_id, "title": card.title,
                "brief": card.brief, "items": list(card.items),
                "text": card.text, "item_states": {},
                "state": "handled", "owner": channel.config.identity.alias,
                "created_at": 0.0, "updated_at": 0.0,
            })
            await channel.state_link.store.refresh()
            await channel.state_link.deny_item(REPO, 731, by="admin:1",
                                               source="card")
            edits_before = len(channel.bot.edits)
            sends_before = len(channel.captured)
            cb, answered = callback(
                cards_mod.callback_data("approve", card.id, "0"))
            await channel._on_aiogram_callback(cb)
            self.assertTrue(answered and "checking" in answered[0].lower(),
                            f"the press was not acked for the old-card check: "
                            f"{answered}")
            shown = [str(edit.get("text") or "")
                     for edit in channel.bot.edits[edits_before:]]
            shown += [str(text) for text, _kw in channel.captured[sends_before:]]
            self.assertTrue(any("already handled" in text.lower() for text in shown),
                            f"a live card's refusal outcome was dropped: {shown}")

class DashboardOrderTests(unittest.TestCase):
    def _channel(self):
        channel = make_channel(make_config(
            control={"chat_id": -1001234567890, "topic_id": 307}))
        channel.control_round = lambda: None
        channel.bot = FakeBot()
        return channel

    def test_dashboard_press_answered_before_first_paced_call(self):
        channel = self._channel()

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
                self.assertEqual(answered, ["Working on Pause..."],
                                 f"the dashboard press was not answered at once: {answered}")
            finally:
                release.set()
                await asyncio.wait_for(task, 5)
                pending = [t for t in getattr(channel, "_self_tasks", set())
                           if not t.done()]
                if pending:
                    await asyncio.gather(*pending)
            notes = [str(m.get("text") or "") for m in channel._test_sender.sent]
            self.assertTrue(any("CONTROL bot.pause" in text and "state=done" in text
                                for text in notes),
                            f"the control outcome was not shown: {notes}")
            self.assertFalse(any("pause done" in text.lower() for text in notes),
                             f"a redundant outcome notice was posted: {notes}")

        run(go())

    def test_confirm_press_keeps_policy_text_before_paced_offer(self):
        channel = self._channel()

        async def go():
            pacer, entered, release = _full_pacer(channel)
            await pacer.acquire()
            channel._group_pacer = pacer
            answered = []

            async def answer(text=""):
                answered.append(text)

            cb = types.SimpleNamespace(
                data="ctl:bot.restart",
                from_user=types.SimpleNamespace(id=ADMIN_ID), answer=answer)
            task = asyncio.create_task(channel._on_aiogram_callback(cb))
            try:
                await asyncio.wait_for(entered.wait(), 2)
                self.assertTrue(
                    answered and "tap again to confirm" in answered[0].lower(),
                    f"the confirm press lost the policy text: {answered}")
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
