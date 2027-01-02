"""Acceptance tests for #980 (slice 2 of #978): Approve opens a topic.

The behaviour sits behind the project setting ``home_coordination`` (off by default).
The tests drive the public transport paths (approval cards, topic opening, the beat) and
do not import any helper added by this change, so the parent run fails on assertions.
"""

from __future__ import annotations

import asyncio
import tempfile
import unittest

from swarmly.state import approvals as approvals_mod
from swarmly.state import keys as K
from swarmly.state.records import Assignment, Link, Topic, now_iso
from swarmly.telegram import topic_cards as cards_mod
from tests.test_issue_approval_cards_971 import _issue, make_env
from tests.test_telegram_channel import event as channel_event
from tests.test_topic_cards import callback, flatten

REPO = "org/app"
GROUP = -1001234567890
TOPIC = 42


def _enable(channel):
    project = channel.effective_projects()["app"]
    project.home_coordination = True
    # Slice 5 (#983) hands routing to the home coordinator when a project has a home topic;
    # these slice-2 tests cover the no-home-topic fallback where code opens the topic itself.
    project.home_topic = None
    return project


def _waiting_keys(channel):
    return [key for key in channel.state_link.store.keys()
            if key.startswith("waiting/")]


async def _seed_work(channel, number, topic=TOPIC, title="round", *,
                     assignee="DeepSeek"):
    stamp = now_iso()
    link = Link(
        id="L1", provider="github", kind="issue",
        ref=f"https://github.com/{REPO}/issues/{number}", role="work",
        title=f"#{number}", status="open", phase="development", phase_at=stamp,
        assignees=([Assignment(agent=assignee, role="developer",
                               assigned_by="admin:1", assigned_at=stamp)]
                   if assignee else []),
        added_by="admin:1", added_at=stamp,
        updated_by="admin:1", updated_at=stamp,
    )
    existing = channel.state_link.store.read(K.topic(topic))
    if isinstance(existing, dict):
        topic_obj = Topic.from_dict(existing)
        topic_obj.links.append(link)
    else:
        topic_obj = Topic(topic_id=topic, chat_id=GROUP, title=title,
                          status="open", opened_by="admin", opened_at=stamp,
                          last_activity=stamp, links=[link])
    await channel.state_link.store.write(K.topic(topic), topic_obj.to_dict())
    await channel.state_link.store.refresh()


def _open_work(channel, number):
    out = []
    for key in channel.state_link.store.keys("topic/"):
        place = K.topic_of(key)
        if place is None or place[1] is not None:
            continue
        data = channel.state_link.store.read(key) or {}
        for link in data.get("links") or []:
            if link.get("role") == "work" and (link.get("status") or "open") == "open" \
                    and (str(link.get("ref") or "").endswith(f"/issues/{number}")
                         or str(link.get("ref") or "").endswith(f"/pull/{number}")):
                out.append((place[0], link))
    return out


def _button(markup, needle):
    for label, data in flatten(markup):
        if needle.lower() in str(label).lower():
            return label, data
    return None


def _shown(channel):
    """What the admin was shown after a press: card edits and notices."""
    out = [str(edit.get("text") or "") for edit in getattr(channel.bot, "edits", [])]
    out += [str(text) for text, _kw in getattr(channel, "captured", [])]
    return "\n".join(out)


async def _post_card(channel, project, number, title="New thing", *,
                     kind_word="issue"):
    await channel.post_monitoring_card(
        project=project, kind="approval",
        items=[f"#{number} {title} ({kind_word})"],
        text=f"1 new GitHub item in app ({REPO}) needs approval.",
        repo=REPO, chat_id=GROUP, thread_id=TOPIC)


class ApproveOpensTopicTests(unittest.IsolatedAsyncioTestCase):
    async def test_approve_marks_waiting_and_opens_new_topic_with_issue_only_brief(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel, _watcher, _client, adapter, _group = await make_env(tmp)
            project = _enable(channel)
            channel._plan_copy = lambda _event: "SECRET HOME CONVERSATION"
            await _post_card(channel, project, 600, "Fix login")
            buttons = flatten(channel.bot.sent[-1]["reply_markup"])
            self.assertEqual([label for label, _ in buttons],
                             ["Approve #600", "Dismiss #600", "Choose topic #600"])
            cb, _ = callback(buttons[0][1])
            await channel._on_aiogram_callback(cb)
            await asyncio.sleep(0)
            store = channel.state_link.store
            self.assertTrue(approvals_mod.is_approved(store, REPO, 600))
            self.assertEqual(len(channel.bot.created), 1,
                             "Approve did not open one new topic")
            work = _open_work(channel, 600)
            self.assertEqual(len(work), 1)
            tid = work[0][0]
            self.assertEqual(_waiting_keys(channel), [],
                             "the waiting mark stayed after the work link opened")
            briefs = [text for text, kw in channel.captured
                      if kw.get("thread_id") == tid and "#600" in text]
            self.assertTrue(briefs, f"no issue brief posted in topic {tid}: "
                                    f"{channel.captured}")
            self.assertIn("Fix login", briefs[0])
            self.assertNotIn("SECRET HOME CONVERSATION", briefs[0],
                             "the new topic copied the home conversation")

    async def test_watcher_card_offers_choose_topic_when_setting_is_on(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel, watcher, client, _adapter, _group = await make_env(tmp)
            _enable(channel)
            await watcher.poll_once()
            client.issues = [_issue(600, "Fix login")]
            await watcher.poll_once()
            buttons = flatten(channel.bot.sent[-1]["reply_markup"])
            self.assertEqual([label for label, _ in buttons],
                             ["Approve #600", "Dismiss #600", "Choose topic #600"])
            cb, _ = callback(buttons[0][1])
            await channel._on_aiogram_callback(cb)
            await asyncio.sleep(0)
            self.assertEqual(len(channel.bot.created), 1)
            self.assertEqual(len(_open_work(channel, 600)), 1)

    async def test_approve_survives_crash_and_recovery_routes_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel, _watcher, _client, _adapter, _group = await make_env(tmp)
            project = _enable(channel)
            await _post_card(channel, project, 601, "Crash recovery")
            buttons = flatten(channel.bot.sent[-1]["reply_markup"])
            channel.bot.fail = "simulated crash while opening"
            cb, _ = callback(buttons[0][1])
            await channel._on_aiogram_callback(cb)
            await asyncio.sleep(0)
            self.assertTrue(approvals_mod.is_approved(
                channel.state_link.store, REPO, 601))
            self.assertEqual(channel.bot.created, [])
            self.assertTrue(_waiting_keys(channel),
                            "the waiting mark did not survive the failed open")
            channel.bot.fail = None
            await channel.state_link.beat()
            await asyncio.sleep(0)
            self.assertEqual(len(channel.bot.created), 1,
                             "recovery did not open exactly one topic")
            self.assertEqual(len(_open_work(channel, 601)), 1)
            self.assertEqual(_waiting_keys(channel), [])
            await channel.state_link.beat()
            self.assertEqual(len(channel.bot.created), 1,
                             "recovery opened a second topic")

    async def test_double_tap_and_two_cards_give_one_topic_and_one_link(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel, _watcher, _client, _adapter, _group = await make_env(tmp)
            project = _enable(channel)
            await _post_card(channel, project, 602, "One topic only")
            first = flatten(channel.bot.sent[-1]["reply_markup"])[0][1]
            await _post_card(channel, project, 602, "One topic only")
            second = flatten(channel.bot.sent[-1]["reply_markup"])[0][1]
            cb1, _ = callback(first)
            await channel._on_aiogram_callback(cb1)
            await asyncio.sleep(0)
            self.assertEqual(len(channel.bot.created), 1)
            again, _ = callback(first)
            await channel._on_aiogram_callback(again)
            await asyncio.sleep(0)
            self.assertEqual(len(channel.bot.created), 1,
                             "a second tap on the same card opened another topic")
            cb2, _ = callback(second)
            await channel._on_aiogram_callback(cb2)
            await asyncio.sleep(0)
            self.assertEqual(len(channel.bot.created), 1,
                             "a second card for the same issue opened another topic")
            self.assertEqual(len(_open_work(channel, 602)), 1,
                             "the same issue ended with two open work links")

    async def test_choose_topic_approves_and_links_to_the_selected_topic(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel, _watcher, _client, _adapter, _group = await make_env(tmp)
            project = _enable(channel)
            await _post_card(channel, project, 603, "Choose existing")
            buttons = flatten(channel.bot.sent[-1]["reply_markup"])
            choose = _button(channel.bot.sent[-1]["reply_markup"], "Choose topic")
            self.assertIsNotNone(choose)
            cb, _ = callback(choose[1])
            await channel._on_aiogram_callback(cb)
            await asyncio.sleep(0)
            self.assertTrue(approvals_mod.is_approved(
                channel.state_link.store, REPO, 603))
            picker = channel.bot.sent[-1]
            labels = [label for label, _ in flatten(picker["reply_markup"])]
            self.assertTrue(any("Open new topic" in label for label in labels),
                            labels)
            existing = _button(picker["reply_markup"], "round")
            self.assertIsNotNone(existing, f"no existing topic button in {labels}")
            cb2, _ = callback(existing[1])
            await channel._on_aiogram_callback(cb2)
            await asyncio.sleep(0)
            self.assertEqual(channel.bot.created, [],
                             "choosing an existing topic created a new one")
            self.assertEqual([tid for tid, _ in _open_work(channel, 603)], [TOPIC])
            self.assertEqual(_waiting_keys(channel), [])

    async def test_choose_topic_open_new_creates_topic_and_link(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel, _watcher, _client, _adapter, _group = await make_env(tmp)
            project = _enable(channel)
            await _post_card(channel, project, 604, "Choose new")
            choose = _button(channel.bot.sent[-1]["reply_markup"], "Choose topic")
            self.assertIsNotNone(choose)
            cb, _ = callback(choose[1])
            await channel._on_aiogram_callback(cb)
            await asyncio.sleep(0)
            new_btn = _button(channel.bot.sent[-1]["reply_markup"], "Open new topic")
            self.assertIsNotNone(new_btn)
            cb2, _ = callback(new_btn[1])
            await channel._on_aiogram_callback(cb2)
            await asyncio.sleep(0)
            self.assertEqual(len(channel.bot.created), 1)
            self.assertEqual(len(_open_work(channel, 604)), 1)
            self.assertEqual(_waiting_keys(channel), [])

    async def test_existing_work_card_offers_use_or_new_and_new_moves_the_link(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel, _watcher, _client, _adapter, _group = await make_env(tmp)
            project = _enable(channel)
            await _seed_work(channel, 605)
            await _post_card(channel, project, 605, "Already linked")
            buttons = flatten(channel.bot.sent[-1]["reply_markup"])
            cb, _ = callback(buttons[0][1])
            await channel._on_aiogram_callback(cb)
            await asyncio.sleep(0)
            self.assertEqual(channel.bot.created, [],
                             "Approve opened a new topic without asking")
            ask = channel.bot.sent[-1]
            labels = [label for label, _ in flatten(ask["reply_markup"])]
            self.assertTrue(any("round" in label for label in labels), labels)
            new_btn = _button(ask["reply_markup"], "Open new topic")
            self.assertIsNotNone(new_btn, labels)
            cb2, _ = callback(new_btn[1])
            await channel._on_aiogram_callback(cb2)
            await asyncio.sleep(0)
            self.assertEqual(len(channel.bot.created), 1)
            work = _open_work(channel, 605)
            self.assertEqual(len(work), 1)
            self.assertNotEqual(work[0][0], TOPIC)
            self.assertEqual([a.get("agent") for a in work[0][1].get("assignees") or []],
                             ["DeepSeek"])
            old = Topic.from_dict(channel.state_link.store.read(K.topic(TOPIC)))
            self.assertEqual(old.link("L1").role, "reference")
            self.assertEqual(_waiting_keys(channel), [])

    async def test_existing_work_card_use_existing_opens_nothing_new(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel, _watcher, _client, _adapter, _group = await make_env(tmp)
            project = _enable(channel)
            await _seed_work(channel, 606)
            await _post_card(channel, project, 606, "Use existing")
            buttons = flatten(channel.bot.sent[-1]["reply_markup"])
            cb, _ = callback(buttons[0][1])
            await channel._on_aiogram_callback(cb)
            await asyncio.sleep(0)
            ask = channel.bot.sent[-1]
            use = _button(ask["reply_markup"], "round")
            self.assertIsNotNone(use)
            cb2, _ = callback(use[1])
            await channel._on_aiogram_callback(cb2)
            await asyncio.sleep(0)
            self.assertEqual(channel.bot.created, [])
            self.assertEqual([tid for tid, _ in _open_work(channel, 606)], [TOPIC])
            self.assertEqual(_waiting_keys(channel), [])

    async def test_over_the_hourly_limit_waits_and_recovery_opens_later(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel, _watcher, _client, _adapter, _group = await make_env(tmp)
            project = _enable(channel)
            channel._topics_opened = [channel._clock()] * 5
            await _post_card(channel, project, 607, "Over limit")
            buttons = flatten(channel.bot.sent[-1]["reply_markup"])
            cb, _ = callback(buttons[0][1])
            await channel._on_aiogram_callback(cb)
            await asyncio.sleep(0)
            self.assertEqual(channel.bot.created, [])
            self.assertTrue(_waiting_keys(channel),
                            "an over-limit issue was not kept waiting")
            self.assertEqual(_open_work(channel, 607), [])
            channel._topics_opened = []
            await channel.state_link.beat()
            await asyncio.sleep(0)
            self.assertEqual(len(channel.bot.created), 1)
            self.assertEqual(len(_open_work(channel, 607)), 1)
            self.assertEqual(_waiting_keys(channel), [])

    async def test_unapproved_waiting_issue_is_refused_when_routing_runs(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel, _watcher, _client, _adapter, _group = await make_env(tmp)
            project = _enable(channel)
            channel._topics_opened = [channel._clock()] * 5
            await _post_card(channel, project, 608, "Unapproved before routing")
            buttons = flatten(channel.bot.sent[-1]["reply_markup"])
            cb, _ = callback(buttons[0][1])
            await channel._on_aiogram_callback(cb)
            await asyncio.sleep(0)
            self.assertTrue(_waiting_keys(channel))
            await channel.state_link.deny_item(REPO, 608, by="admin:1", source="card")
            channel._topics_opened = []
            await channel.state_link.beat()
            await asyncio.sleep(0)
            self.assertEqual(channel.bot.created, [],
                             "an unapproved waiting issue opened a topic")
            self.assertEqual(_open_work(channel, 608), [])

    async def test_approvals_from_before_the_upgrade_are_not_queued(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel, _watcher, _client, _adapter, _group = await make_env(tmp)
            _enable(channel)
            await channel.state_link.approve_item(REPO, 609, by="admin:1")
            await channel.state_link.beat()
            await asyncio.sleep(0)
            self.assertEqual(channel.bot.created, [])
            self.assertEqual(_waiting_keys(channel), [])
            self.assertEqual(_open_work(channel, 609), [])

    async def test_unapproved_after_choose_topic_does_not_open_a_new_topic(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel, _watcher, _client, _adapter, _group = await make_env(tmp)
            project = _enable(channel)
            await _post_card(channel, project, 612, "Unapproved after picker")
            choose = _button(channel.bot.sent[-1]["reply_markup"], "Choose topic")
            self.assertIsNotNone(choose)
            cb, _ = callback(choose[1])
            await channel._on_aiogram_callback(cb)
            await asyncio.sleep(0)
            picker = channel.bot.sent[-1]
            new_btn = _button(picker["reply_markup"], "Open new topic")
            self.assertIsNotNone(new_btn)
            await channel.state_link.deny_item(REPO, 612, by="admin:1", source="card")
            cb2, answered = callback(new_btn[1])
            await channel._on_aiogram_callback(cb2)
            await asyncio.sleep(0)
            self.assertTrue(answered, "the picker press was not answered")
            self.assertIn("not approved", _shown(channel).lower())
            self.assertEqual(channel.bot.created, [],
                             "an unapproved item opened a new topic")
            self.assertEqual(_open_work(channel, 612), [])
            self.assertEqual(_waiting_keys(channel), [])

    async def test_chosen_topic_closed_before_pick_goes_back_to_waiting(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel, _watcher, _client, _adapter, _group = await make_env(tmp)
            project = _enable(channel)
            await _post_card(channel, project, 610, "Closed target")
            choose = _button(channel.bot.sent[-1]["reply_markup"], "Choose topic")
            self.assertIsNotNone(choose)
            cb, _ = callback(choose[1])
            await channel._on_aiogram_callback(cb)
            await asyncio.sleep(0)
            picker = channel.bot.sent[-1]
            use = _button(picker["reply_markup"], "round")
            self.assertIsNotNone(use)
            row = channel.state_link.store.read(K.topic(TOPIC)) or {}
            topic_obj = Topic(topic_id=TOPIC, chat_id=GROUP, title="round",
                              status="closed", opened_by="admin",
                              opened_at=now_iso(), last_activity=now_iso(),
                              links=[])
            await channel.state_link.store.write(K.topic(TOPIC), topic_obj.to_dict())
            await channel.state_link.store.refresh()
            cb2, answered = callback(use[1])
            await channel._on_aiogram_callback(cb2)
            await asyncio.sleep(0)
            self.assertTrue(answered, "the picker press was not answered")
            self.assertIn("closed or deleted", _shown(channel).lower())
            self.assertTrue(_waiting_keys(channel),
                            "the closed target did not leave the issue waiting")
            self.assertEqual(channel.bot.created, [])
            await channel.state_link.beat()
            await asyncio.sleep(0)
            self.assertEqual(len(channel.bot.created), 1,
                             "waiting issue was not reopened in a new topic")
            self.assertEqual(len(_open_work(channel, 610)), 1)
            self.assertEqual(_waiting_keys(channel), [])

    async def test_waiting_mark_clears_when_an_open_work_link_appears(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel, _watcher, _client, _adapter, _group = await make_env(tmp)
            project = _enable(channel)
            channel._topics_opened = [channel._clock()] * 5
            await _post_card(channel, project, 611, "Linked elsewhere")
            cb, _ = callback(flatten(channel.bot.sent[-1]["reply_markup"])[0][1])
            await channel._on_aiogram_callback(cb)
            await asyncio.sleep(0)
            self.assertTrue(_waiting_keys(channel))
            channel._topics_opened = []
            ok, msg = await channel.state_link.link_work_item(
                TOPIC, f"https://github.com/{REPO}/issues/611",
                title="#611 Linked elsewhere", by="admin:1")
            self.assertTrue(ok, msg)
            self.assertEqual(_waiting_keys(channel), [],
                             "an open work link did not clear the waiting mark")
            await channel.state_link.beat()
            await asyncio.sleep(0)
            self.assertEqual(channel.bot.created, [],
                             "a linked waiting issue opened another topic")

    async def test_waiting_key_and_record_normalise_repo_case(self):
        from swarmly.state import approvals as approvals_mod
        self.assertEqual(K.waiting("Owner/Repo", 7), "waiting/owner/repo#7")
        self.assertEqual(K.waiting_of("waiting/Owner/Repo#7"), ("owner/repo", 7))
        with tempfile.TemporaryDirectory() as tmp:
            channel, _watcher, _client, _adapter, _group = await make_env(tmp)
            store = channel.state_link.store
            await approvals_mod.mark_waiting(store, "Owner/Repo", 700, title="Case")
            self.assertTrue(approvals_mod.is_waiting(store, "owner/repo", 700))
            await approvals_mod.clear_waiting(store, "OWNER/REPO", 700)
            self.assertFalse(approvals_mod.is_waiting(store, "Owner/Repo", 700))

    async def test_beat_recovery_waits_for_an_approve_open_in_progress(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel, _watcher, _client, _adapter, _group = await make_env(tmp)
            project = _enable(channel)
            started = asyncio.Event()
            release = asyncio.Event()
            second_called = asyncio.Event()
            original = channel.bot.create_forum_topic
            calls = 0

            async def racing_create(chat_id, name):
                nonlocal calls
                calls += 1
                if calls == 1:
                    started.set()
                    await release.wait()
                else:
                    second_called.set()
                return await original(chat_id, name)

            channel.bot.create_forum_topic = racing_create
            await _post_card(channel, project, 620, "Concurrent beat")
            cb, _ = callback(flatten(channel.bot.sent[-1]["reply_markup"])[0][1])
            approve = asyncio.create_task(channel._on_aiogram_callback(cb))
            await asyncio.wait_for(started.wait(), 2)
            beat = asyncio.create_task(channel.state_link.beat())
            try:
                await asyncio.wait_for(second_called.wait(), 0.3)
            except asyncio.TimeoutError:
                pass
            release.set()
            await asyncio.wait_for(asyncio.gather(approve, beat), 5)
            await asyncio.sleep(0)
            self.assertEqual(len(channel.bot.created), 1,
                             "a concurrent beat opened an extra (orphan) topic")
            self.assertEqual(len(_open_work(channel, 620)), 1)

    async def test_unapproved_during_existing_work_open_changes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel, _watcher, _client, adapter, _group = await make_env(tmp)
            project = _enable(channel)
            await _seed_work(channel, 630)
            await _post_card(channel, project, 630, "Unapproved while moving")
            approve = flatten(channel.bot.sent[-1]["reply_markup"])[0][1]
            cb, _ = callback(approve)
            await channel._on_aiogram_callback(cb)
            await asyncio.sleep(0)
            ask = channel.bot.sent[-1]
            new_btn = _button(ask["reply_markup"], "Open new topic")
            self.assertIsNotNone(new_btn)
            original = channel.bot.create_forum_topic

            async def deny_on_create(chat_id, name):
                await channel.state_link.deny_item(REPO, 630, by="admin:1",
                                                   source="card")
                return await original(chat_id=chat_id, name=name)

            channel.bot.create_forum_topic = deny_on_create
            cb2, answered = callback(new_btn[1])
            await channel._on_aiogram_callback(cb2)
            await asyncio.sleep(0)
            self.assertTrue(answered, "the picker press was not answered")
            self.assertIn("not approved", _shown(channel).lower())
            self.assertEqual([tid for tid, _ in _open_work(channel, 630)], [TOPIC],
                             "the unapproved issue's work link was moved")
            self.assertEqual(adapter.prompts, [], "the unapproved issue woke a turn")
            self.assertEqual(_waiting_keys(channel), [])

    async def test_unapproved_during_new_issue_open_does_not_link_or_wake(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel, _watcher, _client, adapter, _group = await make_env(tmp)
            project = _enable(channel)
            await _post_card(channel, project, 631, "Unapproved while opening")
            original = channel.bot.create_forum_topic

            async def deny_on_create(chat_id, name):
                await channel.state_link.deny_item(REPO, 631, by="admin:1",
                                                   source="card")
                return await original(chat_id=chat_id, name=name)

            channel.bot.create_forum_topic = deny_on_create
            cb, answered = callback(flatten(channel.bot.sent[-1]["reply_markup"])[0][1])
            await channel._on_aiogram_callback(cb)
            await asyncio.sleep(0)
            self.assertTrue(answered, "the approval press was not answered")
            self.assertIn("not approved", _shown(channel).lower())
            self.assertFalse(str(answered[0]).lower().startswith("approved"), answered)
            self.assertEqual(_open_work(channel, 631), [])
            self.assertEqual(adapter.prompts, [], "the unapproved issue woke a turn")
            self.assertEqual(_waiting_keys(channel), [])
            new_briefs = [text for text, kw in channel.captured
                          if kw.get("thread_id") not in (None, TOPIC)
                          and "#631" in text]
            self.assertEqual(new_briefs, [],
                             "the unapproved issue posted a topic brief")

    async def test_non_lease_card_holder_does_not_open_a_topic(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel, _watcher, _client, adapter, _group = await make_env(tmp)
            project = _enable(channel)
            await _post_card(channel, project, 632, "Not lease holder")
            await channel.state_link.store.release_lease()
            cb, answered = callback(flatten(channel.bot.sent[-1]["reply_markup"])[0][1])
            await channel._on_aiogram_callback(cb)
            await asyncio.sleep(0)
            self.assertEqual(channel.bot.created, [],
                             "a non-lease card holder opened a topic")
            self.assertTrue(_waiting_keys(channel))
            self.assertEqual(adapter.prompts, [], "a non-lease card holder woke a turn")
            self.assertTrue(answered, "the approval press was not answered")
            self.assertTrue(any(word in _shown(channel).lower()
                                for word in ("waiting", "coordinator", "holder")),
                            _shown(channel))
            await channel.state_link.store.claim_lease(10 ** 6)
            await channel.state_link.beat()
            await asyncio.sleep(0)
            self.assertEqual(len(channel.bot.created), 1)
            self.assertEqual(len(_open_work(channel, 632)), 1)
            self.assertEqual(_waiting_keys(channel), [])

    async def test_non_lease_picker_holder_does_not_open_a_topic(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel, _watcher, _client, adapter, _group = await make_env(tmp)
            project = _enable(channel)
            await _post_card(channel, project, 633, "Not holder picker")
            choose = _button(channel.bot.sent[-1]["reply_markup"], "Choose topic")
            self.assertIsNotNone(choose)
            cb, _ = callback(choose[1])
            await channel._on_aiogram_callback(cb)
            await asyncio.sleep(0)
            picker = channel.bot.sent[-1]
            new_btn = _button(picker["reply_markup"], "Open new topic")
            self.assertIsNotNone(new_btn)
            await channel.state_link.store.release_lease()
            cb2, answered = callback(new_btn[1])
            await channel._on_aiogram_callback(cb2)
            await asyncio.sleep(0)
            self.assertEqual(channel.bot.created, [],
                             "a non-lease picker press opened a topic")
            self.assertTrue(_waiting_keys(channel))
            self.assertEqual(adapter.prompts, [], "a non-lease picker press woke a turn")
            self.assertTrue(answered, "the approval press was not answered")
            self.assertTrue(any(word in _shown(channel).lower()
                                for word in ("waiting", "coordinator", "holder")),
                            _shown(channel))
            await channel.state_link.store.claim_lease(10 ** 6)
            await channel.state_link.beat()
            await asyncio.sleep(0)
            self.assertEqual(len(channel.bot.created), 1)
            self.assertEqual(len(_open_work(channel, 633)), 1)
            self.assertEqual(_waiting_keys(channel), [])

    async def test_project_setting_is_off_by_default_and_toggle_is_stored(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel, _watcher, _client, _adapter, _group = await make_env(tmp)
            self.assertFalse(bool(getattr(channel.effective_projects()["app"],
                                          "home_coordination", False)))
            reply = await channel._handle_project(channel_event(
                "/project home-coordination app on", author_id=1234567890,
                username="admin", is_bot=False, chat_id=GROUP, thread_id=TOPIC,
                message_id=99))
            self.assertIn("on", str(reply).lower(), reply)
            await channel.state_link.store.refresh()
            await asyncio.sleep(0)
            record = channel.state_link.store.read(K.project("app")) or {}
            self.assertTrue(record.get("home_coordination"))
            self.assertTrue(any(
                "CONTROL project.home_coordination" in text
                and "target=app" in text and "value=on" in text
                for text, _kw in channel.captured), channel.captured)

    async def test_dashboard_control_exists_and_writes_the_same_control_line(self):
        from swarmly.telegram import control
        from swarmly.telegram.desk.actions import DeskActions
        from tests.test_desk_web import desk_config, real_state
        self.assertIsNotNone(control.control("project.home_coordination"))
        with tempfile.TemporaryDirectory() as tmp:
            state = real_state(tmp)
            await state.link.store.start()
            notes = []

            async def send_note(text):
                notes.append(text)

            actions = DeskActions(desk_config(tmp), state=state, send_note=send_note)
            rows = {row["action"]: row for row in actions.controls()["controls"]}
            self.assertIn("project.home_coordination", rows)
            self.assertEqual(rows["project.home_coordination"]["where"], "project")
            await state.link.admin_write("project/app", {
                "repo": REPO, "state": "active", "enabled": True, "members": {},
                "topics": [], "monitoring": True, "home_coordination": False,
                "home_topic": None})
            first = await actions.act({"action": "project.home_coordination",
                                       "target": "app", "value": "on"})
            self.assertTrue(first.get("confirm"), first)
            done = await actions.act({"code": first["confirm"]})
            self.assertTrue(done.get("ok"), done)
            self.assertTrue(any("CONTROL project.home_coordination" in n
                                and "target=app" in n and "value=on" in n
                                for n in notes), notes)
            notes.clear()
            off = await actions.act({"action": "project.home_coordination",
                                     "target": "app", "value": "off"})
            self.assertTrue(off.get("ok"), off)
            self.assertNotIn("confirm", off)
            self.assertTrue(any("CONTROL project.home_coordination" in n
                                and "value=off" in n for n in notes), notes)
