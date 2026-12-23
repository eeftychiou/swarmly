"""Admin-only topic opening (#815): General reply buttons and NEW_TOPIC suggestion cards.

No bot opens a topic. A person's request in General is answered by the transport itself with
buttons (one per active project and one for an orphan topic); a model's ``NEW_TOPIC:`` reply
posts an Open/Dismiss suggestion card in the same place; only the admin's tap opens the topic,
and a non-admin tap is refused. Card state (title, project, brief) lives beside the bot's state
so a card survives a restart, while callback_data carries only a short card id.
"""

from __future__ import annotations

import json
import types
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from swarmly.telegram.adapters.base import AdapterReply
from tests.test_telegram_channel import ADMIN_ID, GROUP, event, make_channel, make_config, run
from tests.test_topic_open import Scripted, ask, drain


class CardBot:
    """The Telegram calls the card flow makes, recorded instead of sent."""

    def __init__(self):
        self.id = None
        self.sent = []
        self.edits = []
        self.created = []
        self.next_id = 500
        self.fail = None

    async def create_forum_topic(self, chat_id, name):
        if self.fail:
            raise RuntimeError(self.fail)
        self.created.append((chat_id, name))
        return types.SimpleNamespace(message_thread_id=40 + len(self.created))

    async def send_message(self, **kwargs):
        self.sent.append(kwargs)
        self.next_id += 1
        return types.SimpleNamespace(message_id=self.next_id)

    async def edit_message_text(self, **kwargs):
        self.edits.append(kwargs)
        return types.SimpleNamespace(message_id=kwargs.get("message_id"))


def flatten(markup):
    """``[(label, callback_data)]`` for a plain-dict or aiogram markup."""
    rows = markup["inline_keyboard"] if isinstance(markup, dict) else markup.inline_keyboard
    out = []
    for row in rows:
        for button in row:
            if isinstance(button, dict):
                out.append((button.get("text"), button.get("callback_data")))
            else:
                out.append((getattr(button, "text", None),
                            getattr(button, "callback_data", None)))
    return out


def callback(data, user=ADMIN_ID):
    answered = []

    async def answer(text=""):
        answered.append(text)

    return (types.SimpleNamespace(data=data, from_user=types.SimpleNamespace(id=user),
                                  answer=answer), answered)


def channel_with(adapter, config=None, **overrides):
    if config is None:
        limits = {"general_turns": "never", "min_seconds_between_messages": 0}
        limits.update(overrides.pop("limits", {}))
        config = make_config(limits=limits, **overrides)
    channel = make_channel(config, adapter=adapter)
    channel.is_coordinator = lambda *a, **k: True
    bot = CardBot()
    channel.bot = bot
    return channel, bot


class SuggestionCardTests(unittest.TestCase):
    """NEW_TOPIC: posts a card; only the admin's Open tap opens a topic."""

    def scenario(self, adapter=None, config=None, **overrides):
        adapter = adapter or Scripted("NEW_TOPIC: research\nCompare the two APIs.",
                                      "REPORT_BACK: done")
        channel, bot = channel_with(adapter, config=config, **overrides)
        return channel, bot, adapter

    def test_new_topic_posts_a_card_and_opens_nothing_until_the_admin_taps(self):
        channel, bot, adapter = self.scenario()

        async def go():
            await channel.handle_event(ask("@HermesBot look into the APIs", thread_id=9400,
                                           message_id=7))
            await drain(channel)
        run(go())
        self.assertEqual(bot.created, [], "NEW_TOPIC opened a topic on its own")
        self.assertEqual(len(adapter.seen), 1, "the brief must not run before the admin opens")
        card = bot.sent[-1]
        self.assertIn("research", card["text"])
        buttons = flatten(card["reply_markup"])
        self.assertEqual([label for label, _ in buttons], ["Open", "Dismiss"])
        self.assertTrue(all(len(str(data).encode()) <= 64 for _, data in buttons), buttons)
        self.assertNotIn("research", buttons[0][1])
        self.assertNotIn("Compare", buttons[0][1])

        cb, answered = callback(buttons[0][1])

        async def tap():
            await channel._on_aiogram_callback(cb)
            await drain(channel)
        run(tap())
        self.assertEqual(bot.created, [(GROUP, "Hermes: research")])
        self.assertEqual(len(adapter.seen), 2)
        self.assertIn("You opened this topic", adapter.seen[1].text)
        self.assertTrue(answered, "the callback was never answered")
        # A second tap on the opened card opens no second topic.
        cb2, answered2 = callback(buttons[0][1])
        run(channel._on_aiogram_callback(cb2))
        self.assertEqual(len(bot.created), 1)
        self.assertTrue(answered2 and "already" in answered2[0].lower(), answered2)

    def test_a_non_admin_tap_is_refused_and_opens_nothing(self):
        channel, bot, _ = self.scenario()

        async def go():
            await channel.handle_event(ask("@HermesBot look into the APIs", thread_id=9400,
                                           message_id=7))
            await drain(channel)
        run(go())
        self.assertTrue(bot.sent, "no suggestion card was posted")
        buttons = flatten(bot.sent[-1]["reply_markup"])
        cb, answered = callback(buttons[0][1], user=42)

        async def tap():
            await channel._on_aiogram_callback(cb)
        run(tap())
        self.assertEqual(bot.created, [])
        self.assertTrue(answered and "admin" in answered[0].lower(), answered)

    def test_dismiss_closes_the_card_and_opens_nothing(self):
        channel, bot, _ = self.scenario()

        async def go():
            await channel.handle_event(ask("@HermesBot look into the APIs", thread_id=9400,
                                           message_id=7))
            await drain(channel)
        run(go())
        buttons = flatten(bot.sent[-1]["reply_markup"])
        cb, answered = callback(buttons[1][1])

        async def tap():
            await channel._on_aiogram_callback(cb)
        run(tap())
        self.assertEqual(bot.created, [])
        self.assertTrue(answered, "the callback was never answered")
        self.assertTrue(bot.edits, "the dismissed card was not edited")
        self.assertEqual(flatten(bot.edits[-1]["reply_markup"]), [])

    def test_a_pre_827_saved_card_still_loads(self):
        """#867 F2: rows saved before monitoring added card fields still load and open."""
        from swarmly.telegram.topic_cards import callback_data
        with TemporaryDirectory() as tmp:
            config = make_config(
                limits={"general_turns": "never", "min_seconds_between_messages": 0},
                state={"dir": tmp},
            )
            config.source_path = Path(tmp) / "config.yaml"
            first, _bot = channel_with(Scripted("no turn"), config=config)
            path = first._topic_cards_path()
            self.assertIsNotNone(path)
            legacy = {
                "id": "oldcard123", "kind": "suggestion", "chat_id": GROUP,
                "thread_id": None, "message_id": None, "title": "old title",
                "brief": "old brief", "project": "", "projects": [],
                "source_chat_id": GROUP, "source_thread_id": None,
                "source_message_id": 7, "source_text": "old request",
                "author_id": ADMIN_ID, "author_username": "alice",
                "author_is_bot": False, "state": "open",
                "opened_thread_id": None, "opened_name": "",
                "created_at": 1000.0, "opened_by": ADMIN_ID,
            }
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({"cards": [legacy]}), encoding="utf-8")
            second, bot = channel_with(Scripted("REPORT_BACK: done"), config=config)
            card = second._topic_cards.get("oldcard123")
            self.assertIsNotNone(card, "a pre-#827 saved card was dropped on load")
            self.assertEqual(card.title, "old title")
            self.assertEqual(card.source_text, "old request")
            self.assertEqual(card.items, [])
            self.assertEqual(card.repo, "")
            self.assertEqual(card.text, "")
            self.assertEqual((card.issue_count, card.pr_count), (0, 0))
            cb, _ = callback(callback_data("open", "oldcard123"))
            run(second._on_aiogram_callback(cb))
            self.assertTrue(bot.created, "the legacy card no longer opens a topic")

    def test_the_card_survives_a_restart(self):
        with TemporaryDirectory() as tmp:
            config = make_config(
                limits={"general_turns": "never", "min_seconds_between_messages": 0},
                state={"dir": tmp},
            )
            config.source_path = Path(tmp) / "config.yaml"
            first, bot = channel_with(Scripted("NEW_TOPIC: research\nCompare the two APIs."),
                                      config=config)
            run(first.handle_event(ask("@HermesBot look into the APIs", thread_id=9400,
                                       message_id=7)))
            self.assertTrue(bot.sent, "no suggestion card was posted")
            open_data = flatten(bot.sent[-1]["reply_markup"])[0][1]

            second, bot2 = channel_with(Scripted("REPORT_BACK: done"), config=config)
            cb, _ = callback(open_data)
            run(second._on_aiogram_callback(cb))
            self.assertEqual(bot2.created, [(GROUP, "Hermes: research")],
                             "a card posted before a restart could not be opened")


class GeneralCardTests(unittest.TestCase):
    """A person's request in General: transport reply with buttons, no work turn."""

    def test_general_replies_with_buttons_and_opens_no_topic_or_turn(self):
        with TemporaryDirectory() as tmp:
            adapter = Scripted("a model turn must not run")
            channel, bot = channel_with(
                adapter,
                projects={"presshub": {"repo": "eeftychiou/presshub", "cwd": tmp}},
            )
            channel.sent = []
            original_send = channel.send

            async def capture(text, **kw):
                channel.sent.append((text, kw))
                return await original_send(text, **kw)
            channel.send = capture

            async def go():
                await channel.handle_event(ask("@HermesBot start work on project presshub"))
                await drain(channel)
            run(go())
            self.assertEqual(adapter.seen, [], "a work turn ran in General")
            self.assertEqual(bot.created, [], "General opened a topic on its own")
            card = bot.sent[-1]
            self.assertIn("General is for setup", card["text"])
            buttons = flatten(card["reply_markup"])
            labels = [label for label, _ in buttons]
            self.assertIn("presshub", labels)
            self.assertEqual(labels[-1], "Orphan topic")
            self.assertTrue(all(len(str(data).encode()) <= 64 for _, data in buttons))
            self.assertFalse(any("presshub" in str(data) for _, data in buttons),
                             "the project key rides in card state, not callback_data")
            orphan = buttons[-1]
            cb, answered = callback(orphan[1])

            async def tap():
                await channel._on_aiogram_callback(cb)
                await drain(channel)
            run(tap())
            self.assertEqual(len(bot.created), 1, "the admin's tap did not open a topic")
            self.assertTrue(answered)
            thread = bot.created[0] and 41
            first = [(text, kw) for text, kw in channel.sent
                     if kw.get("thread_id") == thread and "Request from @alice" in text]
            self.assertTrue(first, "the request was not posted as the topic's first message")

    def test_the_project_button_binds_the_topic_to_that_project(self):
        with TemporaryDirectory() as tmp:
            adapter = Scripted("no turn")
            channel, bot = channel_with(
                adapter, projects={"presshub": {"repo": "eeftychiou/presshub", "cwd": tmp}})
            bound = []
            original_bind = channel._bind_new_topic_to_project

            async def capture_bind(ev, home, thread_id, project=None):
                bound.append((thread_id, getattr(project, "key", None)))
                return await original_bind(ev, home, thread_id, project)
            channel._bind_new_topic_to_project = capture_bind
            run(channel.handle_event(ask("@HermesBot start work on project presshub")))
            card = bot.sent[-1]
            data = next(data for label, data in flatten(card["reply_markup"])
                        if label == "presshub")
            cb, answered = callback(data)

            async def tap():
                await channel._on_aiogram_callback(cb)
                await drain(channel)
            run(tap())
            self.assertTrue(answered)
            self.assertEqual(bot.created, [(GROUP, "Hermes: start work on project presshub")])
            self.assertEqual(bound, [(41, "presshub")])

    def test_a_non_admin_tap_on_the_general_card_is_refused(self):
        with TemporaryDirectory() as tmp:
            channel, bot = channel_with(
                Scripted("no turn"), projects={"presshub": {"repo": "org/presshub", "cwd": tmp}})
            run(channel.handle_event(ask("@HermesBot start work on project presshub")))
            buttons = flatten(bot.sent[-1]["reply_markup"])
            cb, answered = callback(buttons[0][1], user=42)
            run(channel._on_aiogram_callback(cb))
            self.assertEqual(bot.created, [])
            self.assertTrue(answered and "admin" in answered[0].lower(), answered)

    def test_an_unknown_project_hint_names_project_new_not_add(self):
        channel, bot = channel_with(Scripted("no turn"))
        channel.sent = []
        original_send = channel.send

        async def capture(text, **kw):
            result = await original_send(text, **kw)
            channel.sent.append((text, kw, result))
            return result
        channel.send = capture

        async def go():
            await channel.handle_event(ask("@HermesBot start work on project presshub"))
            await drain(channel)
        run(go())
        buttons = flatten(bot.sent[-1]["reply_markup"])
        cb, _ = callback(buttons[-1][1])

        async def tap():
            await channel._on_aiogram_callback(cb)
            await drain(channel)
        run(tap())
        briefs = [text for text, kw, result in channel.sent
                  if kw.get("thread_id") == 41 and result is not None]
        self.assertTrue(briefs, channel.sent)
        self.assertIn("/project new", briefs[0])
        self.assertNotIn("/project add", briefs[0])

    def test_only_the_coordinator_answers_a_persons_request_in_general(self):
        adapter = Scripted("no turn")
        channel, bot = channel_with(adapter)
        channel.is_coordinator = lambda *a, **k: False
        run(channel.handle_event(ask("@HermesBot start work on project presshub")))
        self.assertEqual(adapter.seen, [])
        self.assertEqual(bot.sent, [])
        self.assertEqual(bot.created, [])


class StatusExceptionTests(unittest.TestCase):
    """@coordinator status is the one model turn allowed in General (read-only)."""

    def test_coordinator_status_runs_in_general_and_can_ask_a_topic(self):
        adapter = Scripted("Swarm status: all clear.",
                           "POST_TO_TOPIC: 42\n@CodexBot how is the work on #12 going?")
        channel, bot = channel_with(adapter)
        channel.topics.remember(GROUP, 42, "presshub work")
        channel.sent = []
        original_send = channel.send

        async def capture(text, **kw):
            result = await original_send(text, **kw)
            channel.sent.append((text, kw, result))
            return result
        channel.send = capture

        async def go():
            await channel.handle_event(ask("@coordinator status", message_id=1))
            await channel.handle_event(ask("@coordinator status again", message_id=2))
            await drain(channel)
        run(go())
        self.assertEqual(len(adapter.seen), 2, "the coordinator's status turn did not run")
        self.assertEqual(bot.created, [])
        general = [(text, kw) for text, kw, result in channel.sent
                   if kw.get("thread_id") is None and result is not None
                   and "Swarm status" in text]
        self.assertTrue(general, "the status answer was not posted in General")
        self.assertTrue(any("Swarm status" in s["text"]
                            for s in channel._test_sender.sent),
                        "the General send was refused, not posted")
        posted = [(text, kw) for text, kw, result in channel.sent
                  if kw.get("thread_id") == 42 and result is not None]
        self.assertTrue(any("how is the work on #12 going?" in t for t, _ in posted), posted)

    def test_a_non_coordinator_answers_no_status_request(self):
        adapter = Scripted("I should not answer.")
        channel, bot = channel_with(adapter)
        channel.is_coordinator = lambda *a, **k: False
        run(channel.handle_event(ask("@coordinator status", message_id=1)))
        self.assertEqual(adapter.seen, [])
        self.assertEqual(bot.sent, [])


class PostToTopicScopeTests(unittest.TestCase):
    """A project coordinator may post only inside its project; the swarm coordinator is the
    one exception, and General or an orphan topic has no project to leak."""

    def channel(self):
        with TemporaryDirectory() as tmp:
            channel, _ = channel_with(
                Scripted("no turn"),
                projects={
                    "alpha": {"repo": "org/alpha", "cwd": tmp, "topics": [42, 44]},
                    "beta": {"repo": "org/beta", "cwd": tmp, "topics": [43]},
                },
            )
        channel.is_coordinator = lambda *a, **k: False
        channel.routing_coordinator = lambda chat_id, thread_id: "Hermes"
        for thread in (42, 43, 44, 46):
            channel.topics.remember(GROUP, thread, f"topic {thread}")
        return channel

    def test_a_project_coordinator_cannot_cross_projects(self):
        channel = self.channel()
        source = event("@HermesBot dispatch", author_id=ADMIN_ID, username="admin",
                       is_bot=False, thread_id=42)
        self.assertIn("across projects", channel._topic_post_refusal(source, 43) or "")
        self.assertIsNone(channel._topic_post_refusal(source, 44))

    def test_the_swarm_coordinator_may_ask_across_projects(self):
        channel = self.channel()
        channel.is_coordinator = lambda *a, **k: True
        source = event("@HermesBot dispatch", author_id=ADMIN_ID, username="admin",
                       is_bot=False, thread_id=42)
        self.assertIsNone(channel._topic_post_refusal(source, 43))

    def test_an_orphan_source_may_post_to_a_project_topic(self):
        channel = self.channel()
        source = event("@HermesBot dispatch", author_id=ADMIN_ID, username="admin",
                       is_bot=False, thread_id=46)
        self.assertIsNone(channel._topic_post_refusal(source, 43))


class TopicChoiceCardTests(unittest.TestCase):
    """#948: NEW_TOPIC never moves work to another topic without the admin's tap."""

    def setup_channel(self, reply_text: str, *, state_dir: str = ""):
        if state_dir:
            cfg = make_config(
                limits={"general_turns": "never", "min_seconds_between_messages": 0},
                state={"dir": state_dir},
            )
            cfg.source_path = Path(state_dir) / "config.yaml"
            channel, bot = channel_with(Scripted(reply_text), config=cfg)
        else:
            channel, bot = channel_with(Scripted(reply_text))
        channel.topics.remember(GROUP, 42, "Swarmly outstanding issues")
        channel.topics.remember(GROUP, 44, "Swarmly Theme 4")
        channel._topic_for_brief = lambda text: (
            (GROUP, 44) if "#945" in (text or "") else None)
        return channel, bot

    def test_brief_mentioning_linked_item_does_not_match_when_title_is_unlinked(self):
        channel, bot = self.setup_channel(
            "NEW_TOPIC: #946 Admin inbox\n@Codex_dd_bot check once #945 is done")
        sent_to = []
        orig_send = channel.send

        async def capture(text, **kw):
            sent_to.append((kw.get("thread_id"), text))
            return await orig_send(text, **kw)
        channel.send = capture

        async def go():
            await channel.handle_event(ask("@HermesBot plan #946", thread_id=42))
            await drain(channel)
        run(go())
        self.assertFalse(any(tid == 44 for tid, _ in sent_to), sent_to)
        self.assertEqual(bot.created, [])
        card_msg = bot.sent[-1]
        labels = [lbl for lbl, _ in flatten(card_msg["reply_markup"])]
        self.assertEqual(labels, ["Open", "Dismiss"])

    def test_title_linked_elsewhere_posts_three_button_choice_card_and_dispatches_nothing(self):
        channel, bot = self.setup_channel(
            "NEW_TOPIC: #945 Admin inbox\n@Codex_dd_bot check #945")
        sent_to = []
        orig_send = channel.send

        async def capture(text, **kw):
            sent_to.append((kw.get("thread_id"), text))
            return await orig_send(text, **kw)
        channel.send = capture

        async def go():
            await channel.handle_event(ask("@HermesBot check #945", thread_id=42))
            await drain(channel)
        with mock.patch.object(channel, "_mirror_handoffs", wraps=channel._mirror_handoffs) as mir:
            run(go())
        mir.assert_not_called()
        self.assertEqual(channel._pending_handoffs, {})
        self.assertEqual(channel._self_tasks, set())
        self.assertFalse(any(tid == 44 for tid, _ in sent_to), sent_to)
        self.assertEqual(bot.created, [])
        card_msg = bot.sent[-1]
        self.assertIn("Swarmly Theme 4", card_msg["text"])
        labels = [lbl for lbl, _ in flatten(card_msg["reply_markup"])]
        self.assertEqual(labels, ['Continue in "Swarmly Theme 4"', "Open new topic", "Stay here"])

    def test_choice_card_continue_open_and_stay_buttons(self):
        # 1) Continue in "<topic>"
        ch1, bot1 = self.setup_channel("NEW_TOPIC: #945 Admin inbox\nDo #945")
        posted1 = []
        orig1 = ch1.send

        async def cap1(text, **kw):
            posted1.append((kw.get("thread_id"), text))
            return await orig1(text, **kw)
        ch1.send = cap1
        run(ch1.handle_event(ask("@HermesBot go", thread_id=42)))
        run(drain(ch1))
        btns1 = flatten(bot1.sent[-1]["reply_markup"])
        cb_cont, ans1 = callback(btns1[0][1])

        async def tap1():
            await ch1._on_aiogram_callback(cb_cont)
            await drain(ch1)
        run(tap1())
        self.assertTrue(any(tid == 44 and "Do #945" in txt for tid, txt in posted1), posted1)
        self.assertTrue(ans1)
        # Second tap does nothing
        cb_cont2, ans1_2 = callback(btns1[0][1])
        run(ch1._on_aiogram_callback(cb_cont2))
        self.assertIn("already", ans1_2[0].lower())

        # 2) Open new topic
        ch2, bot2 = self.setup_channel("NEW_TOPIC: #945 Admin inbox\nDo #945")
        run(ch2.handle_event(ask("@HermesBot go", thread_id=42)))
        run(drain(ch2))
        btns2 = flatten(bot2.sent[-1]["reply_markup"])
        cb_open, _ = callback(btns2[1][1])

        async def tap2():
            await ch2._on_aiogram_callback(cb_open)
            await drain(ch2)
        run(tap2())
        self.assertEqual(bot2.created, [(GROUP, "Hermes: #945 Admin inbox")])

        # 3) Stay here
        ch3, bot3 = self.setup_channel("NEW_TOPIC: #945 Admin inbox\nStay #945")
        posted3 = []
        orig3 = ch3.send

        async def cap3(text, **kw):
            posted3.append((kw.get("thread_id"), text))
            return await orig3(text, **kw)
        ch3.send = cap3
        run(ch3.handle_event(ask("@HermesBot go", thread_id=42)))
        run(drain(ch3))
        btns3 = flatten(bot3.sent[-1]["reply_markup"])
        cb_stay, _ = callback(btns3[2][1])

        async def tap3():
            await ch3._on_aiogram_callback(cb_stay)
            await drain(ch3)
        run(tap3())
        self.assertTrue(any(tid == 42 and "Stay #945" in txt for tid, txt in posted3), posted3)

    def test_choice_card_non_admin_refused_and_survives_restart(self):
        with TemporaryDirectory() as tmp:
            ch1, bot1 = self.setup_channel(
                "NEW_TOPIC: #945 Admin inbox\nDo #945", state_dir=tmp)
            run(ch1.handle_event(ask("@HermesBot go", thread_id=42)))
            run(drain(ch1))
            btns = flatten(bot1.sent[-1]["reply_markup"])
            cb_bad, ans_bad = callback(btns[1][1], user=99999)
            run(ch1._on_aiogram_callback(cb_bad))
            self.assertEqual(bot1.created, [])
            self.assertIn("admin", ans_bad[0].lower())

            ch2, bot2 = self.setup_channel("no turn", state_dir=tmp)
            cb_ok, _ = callback(btns[1][1])

            async def tap_ok():
                await ch2._on_aiogram_callback(cb_ok)
                await drain(ch2)
            run(tap_ok())
            self.assertEqual(bot2.created, [(GROUP, "Hermes: #945 Admin inbox")])

    def test_choice_card_deleted_or_closed_target_handled_at_tap_time(self):
        ch, bot = self.setup_channel("NEW_TOPIC: #945 Admin inbox\nDo #945")
        run(ch.handle_event(ask("@HermesBot go", thread_id=42)))
        run(drain(ch))
        btns = flatten(bot.sent[-1]["reply_markup"])
        ch._dead_topics.add((GROUP, 44))
        cb_cont, ans = callback(btns[0][1])
        run(ch._on_aiogram_callback(cb_cont))
        self.assertIn("deleted or closed", ans[0].lower())
        # Card stays open so Open new topic still works
        cb_open, _ = callback(btns[1][1])
        run(ch._on_aiogram_callback(cb_open))
        self.assertEqual(bot.created, [(GROUP, "Hermes: #945 Admin inbox")])

    def test_choice_card_closed_store_record_refuses_without_posting(self):
        cfg = make_config(limits={"general_turns": "allow", "min_seconds_between_messages": 0})
        ch, bot = channel_with(Scripted("NEW_TOPIC: #945 Admin inbox\nDo #945"), config=cfg)
        ch.topics.remember(GROUP, 42, "Swarmly outstanding issues")
        ch.topics.remember(GROUP, 44, "Swarmly Theme 4")
        ch._topic_for_brief = lambda text: ((GROUP, 44) if "#945" in (text or "") else None)
        ch.state_link.store = type("FakeStore", (), {
            "ready": False,
            "keys": staticmethod(lambda prefix="": []),
            "read": staticmethod(lambda key: {"status": "closed"} if key == "topic/44" else None),
        })()
        posted = []
        orig_send = ch.send

        async def cap(text, **kw):
            posted.append((kw.get("thread_id"), text))
            return await orig_send(text, **kw)
        ch.send = cap

        run(ch.handle_event(ask("@HermesBot go", thread_id=42)))
        run(drain(ch))
        btns = flatten(bot.sent[-1]["reply_markup"])
        cb_cont, ans = callback(btns[0][1])
        run(ch._on_aiogram_callback(cb_cont))
        self.assertIn("deleted or closed", ans[0].lower())
        self.assertEqual(posted, [])
        cb_open, _ = callback(btns[1][1])
        run(ch._on_aiogram_callback(cb_open))
        self.assertEqual(bot.created, [(GROUP, "Hermes: #945 Admin inbox")])

    def test_choice_card_topic_gone_on_send_never_reroutes_to_general(self):
        from swarmly.telegram.channel import TopicGone
        cfg = make_config(limits={"general_turns": "allow", "min_seconds_between_messages": 0})
        ch, bot = channel_with(Scripted("NEW_TOPIC: #945 Admin inbox\nDo #945"), config=cfg)
        ch.topics.remember(GROUP, 42, "Swarmly outstanding issues")
        ch.topics.remember(GROUP, 44, "Swarmly Theme 4")
        ch._topic_for_brief = lambda text: ((GROUP, 44) if "#945" in (text or "") else None)
        run(ch.handle_event(ask("@HermesBot go", thread_id=42)))
        run(drain(ch))
        btns = flatten(bot.sent[-1]["reply_markup"])

        sent_threads = []
        async def fail_gone(text, reply_to=None, chat_id=None, on_attempt=None,
                            return_message_id=False, allow_when_frozen=False,
                            address_peers=True, thread_id=None, silent=False, notice=False):
            sent_threads.append((thread_id, text))
            if thread_id == 44:
                raise TopicGone("thread deleted")
            return None
        ch._send_locked = fail_gone
        ch._send_rest_in_general = mock.AsyncMock()

        cb_cont, ans = callback(btns[0][1])
        run(ch._on_aiogram_callback(cb_cont))
        self.assertIn("deleted or closed", ans[0].lower())
        ch._send_rest_in_general.assert_not_called()
        self.assertFalse(any(tid is None for tid, _ in sent_threads), sent_threads)
        self.assertFalse(any("continued in" in txt for _, txt in sent_threads), sent_threads)
        # Card stays open so Stay here still works
        cb_stay, stay_ans = callback(btns[2][1])
        run(ch._on_aiogram_callback(cb_stay))
        self.assertIn("kept", stay_ans[0].lower())


if __name__ == "__main__":
    unittest.main()
