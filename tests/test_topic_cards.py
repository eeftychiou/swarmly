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


def _shown(channel):
    """What the admin was shown after a press: card edits and notices."""
    out = [str(edit.get("text") or "") for edit in getattr(channel.bot, "edits", [])]
    out += [str(m.get("text") or "") for m in getattr(channel._test_sender, "sent", [])]
    return "\n".join(out)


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

    def linked(self, mapping):
        def lookup(refs, repo=None):
            for ref in refs:
                if ref in mapping:
                    return mapping[ref]
            return None
        return lookup

    def record_sends(self, channel):
        sent = []
        original_send = channel.send

        async def tracked(text, **kw):
            result = await original_send(text, **kw)
            sent.append((text, kw, result))
            return result

        channel.send = tracked
        return sent

    def test_title_unlinked_brief_mentions_linked_item_posts_normal_suggestion_card(self):
        adapter = Scripted(
            "NEW_TOPIC: #946 Admin inbox\n@CodexBot draft #946 once #945 is done.")
        channel, bot = channel_with(adapter)
        sent = self.record_sends(channel)
        channel.topics.remember(GROUP, 9500, "Swarmly Theme 4")
        channel.state_link.topic_for_refs = self.linked({"#945": (GROUP, 9500)})

        run(channel.handle_event(ask("@HermesBot design #946", thread_id=9400, message_id=7)))
        self.assertEqual(bot.created, [])
        posted_elsewhere = [t for t, kw, _ in sent if kw.get("thread_id") == 9500]
        self.assertEqual(posted_elsewhere, [], posted_elsewhere)
        self.assertEqual(len(bot.sent), 1)
        buttons = [label for label, _ in flatten(bot.sent[0]["reply_markup"])]
        self.assertEqual(buttons, ["Open", "Dismiss"])

    def test_title_linked_elsewhere_posts_three_button_card_and_continue_posts_there(self):
        adapter = Scripted("NEW_TOPIC: #945 review\n@CodexBot please review #945.")
        channel, bot = channel_with(adapter)
        sent = self.record_sends(channel)
        channel.topics.remember(GROUP, 9500, "Swarmly Theme 4")
        channel.state_link.topic_for_refs = self.linked({"#945": (GROUP, 9500)})

        run(channel.handle_event(ask("@HermesBot review #945", thread_id=9400, message_id=7)))
        self.assertEqual(bot.created, [])
        self.assertEqual([t for t, kw, _ in sent if kw.get("thread_id") == 9500], [])
        self.assertEqual(len(bot.sent), 1)
        card = bot.sent[0]
        self.assertIn("Swarmly Theme 4", card["text"])
        buttons = flatten(card["reply_markup"])
        self.assertEqual(
            [label for label, _ in buttons],
            ['Continue in "Swarmly Theme 4"', "Open new topic", "Stay here"])
        self.assertTrue(all(len(str(data).encode()) <= 64 for _, data in buttons), buttons)

        # Non-admin tap is refused and posts nothing.
        cb_other, ans_other = callback(buttons[0][1], user=999999)
        run(channel._on_aiogram_callback(cb_other))
        self.assertIn("Only the admin", ans_other[0])
        self.assertEqual([t for t, kw, _ in sent if kw.get("thread_id") == 9500], [])

        # Admin taps Continue in "Swarmly Theme 4".
        edits_before = len(bot.edits)
        cb, ans = callback(buttons[0][1])
        run(channel._on_aiogram_callback(cb))
        self.assertTrue(ans, "the press was not answered")
        self.assertIn("swarmly theme 4", _shown(channel).lower())
        self.assertEqual(len(bot.edits) - edits_before, 1,
                         f"Continue press made extra card edits: {bot.edits}")
        self.assertIn("continued in https://t.me/c/",
                      str(bot.edits[-1]["text"]).lower())
        posted = [t for t, kw, _ in sent if kw.get("thread_id") == 9500]
        self.assertTrue(any("please review #945" in t for t in posted), posted)
        self.assertEqual(bot.created, [])

        # Second tap does nothing.
        before = len(sent)
        cb2, ans2 = callback(buttons[0][1])
        run(channel._on_aiogram_callback(cb2))
        self.assertIn("already handled", ans2[0].lower())
        self.assertEqual(len(sent), before)

    def test_choice_card_open_new_topic_and_stay_here_buttons(self):
        # 1) Open new topic
        adapter1 = Scripted("NEW_TOPIC: #945 review\nCheck #945.", "done")
        ch1, bot1 = channel_with(adapter1)
        ch1.topics.remember(GROUP, 9500, "Swarmly Theme 4")
        ch1.state_link.topic_for_refs = self.linked({"#945": (GROUP, 9500)})
        run(ch1.handle_event(ask("@HermesBot review #945", thread_id=9400, message_id=7)))
        buttons1 = flatten(bot1.sent[0]["reply_markup"])
        cb_open, ans_open = callback(buttons1[1][1])
        async def tap1():
            await ch1._on_aiogram_callback(cb_open)
            await drain(ch1)
        run(tap1())
        # #1155: tapping Open new topic re-checks for an open work topic and retires the card.
        self.assertEqual(bot1.created, [])
        self.assertIn("already worked in", bot1.edits[-1]["text"].lower())
        self.assertIn("Swarmly Theme 4", bot1.edits[-1]["text"])
        cb_open2, ans_open2 = callback(buttons1[1][1])
        run(ch1._on_aiogram_callback(cb_open2))
        self.assertIn("already handled", ans_open2[0].lower())

        # 2) Stay here
        adapter2 = Scripted("NEW_TOPIC: #945 review\nCheck #945 here.", "done")
        ch2, bot2 = channel_with(adapter2)
        sent2 = self.record_sends(ch2)
        ch2.topics.remember(GROUP, 9500, "Swarmly Theme 4")
        ch2.state_link.topic_for_refs = self.linked({"#945": (GROUP, 9500)})
        run(ch2.handle_event(ask("@HermesBot review #945", thread_id=9400, message_id=7)))
        buttons2 = flatten(bot2.sent[0]["reply_markup"])
        cb_stay, ans_stay = callback(buttons2[2][1])
        async def tap2():
            await ch2._on_aiogram_callback(cb_stay)
            await drain(ch2)
        run(tap2())
        self.assertEqual(bot2.created, [])
        here_posts = [t for t, kw, _ in sent2 if kw.get("thread_id") == 9400]
        self.assertTrue(any("Check #945 here." in t for t in here_posts), here_posts)
        cb_stay2, ans_stay2 = callback(buttons2[2][1])
        run(ch2._on_aiogram_callback(cb_stay2))
        self.assertIn("already handled", ans_stay2[0].lower())

    def test_choice_card_survives_restart(self):
        with TemporaryDirectory() as tmp:
            cfg1 = make_config(
                limits={"general_turns": "never", "min_seconds_between_messages": 0},
                state={"dir": tmp},
            )
            cfg1.source_path = Path(tmp) / "config.yaml"
            ch1, bot1 = channel_with(
                Scripted("NEW_TOPIC: #945 review\n@CodexBot review #945."), config=cfg1)
            ch1.topics.remember(GROUP, 9500, "Swarmly Theme 4")
            ch1.state_link.topic_for_refs = self.linked({"#945": (GROUP, 9500)})
            run(ch1.handle_event(ask("@HermesBot review #945", thread_id=9400, message_id=7)))
            buttons = flatten(bot1.sent[0]["reply_markup"])

            cfg2 = make_config(
                limits={"general_turns": "never", "min_seconds_between_messages": 0},
                state={"dir": tmp},
            )
            cfg2.source_path = Path(tmp) / "config.yaml"
            ch2, _bot2 = channel_with(Scripted("no turn"), config=cfg2)
            sent2 = self.record_sends(ch2)
            ch2.topics.remember(GROUP, 9500, "Swarmly Theme 4")
            cb, ans = callback(buttons[0][1])
            run(ch2._on_aiogram_callback(cb))
            self.assertTrue(ans, "the press was not answered")
            self.assertIn("swarmly theme 4", _shown(ch2).lower())
            posted = [t for t, kw, _ in sent2 if kw.get("thread_id") == 9500]
            self.assertTrue(any("review #945" in t for t in posted), posted)

    def test_choice_card_handles_deleted_or_closed_target_topic_at_tap_time(self):
        adapter = Scripted("NEW_TOPIC: #945 review\n@CodexBot review #945.")
        channel, bot = channel_with(adapter)
        sent = self.record_sends(channel)
        channel.topics.remember(GROUP, 9500, "Swarmly Theme 4")
        channel.state_link.topic_for_refs = self.linked({"#945": (GROUP, 9500)})
        run(channel.handle_event(ask("@HermesBot review #945", thread_id=9400, message_id=7)))
        buttons = flatten(bot.sent[0]["reply_markup"])

        channel.state_link.topic_gone(9500, deleted=True)
        cb, ans = callback(buttons[0][1])
        run(channel._on_aiogram_callback(cb))
        self.assertTrue(ans, "the press was not answered")
        self.assertIn("closed or deleted", _shown(channel).lower())
        self.assertEqual([t for t, kw, _ in sent if kw.get("thread_id") == 9500], [])
        self.assertTrue(bot.edits)
        edited_buttons = [label for label, _ in flatten(bot.edits[-1]["reply_markup"])]
        self.assertEqual(edited_buttons, ["Open new topic", "Stay here"])

    def test_choice_card_closed_store_record_refuses_without_posting(self):
        cfg = make_config(limits={"general_turns": "allow", "min_seconds_between_messages": 0})
        channel, bot = channel_with(
            Scripted("NEW_TOPIC: #945 review\n@CodexBot review #945."), config=cfg)
        sent = self.record_sends(channel)
        channel.topics.remember(GROUP, 9500, "Swarmly Theme 4")
        channel.state_link.topic_for_refs = self.linked({"#945": (GROUP, 9500)})
        run(channel.handle_event(ask("@HermesBot review #945", thread_id=9400, message_id=7)))
        buttons = flatten(bot.sent[0]["reply_markup"])

        channel.state_link.store = types.SimpleNamespace(
            ready=False,
            keys=lambda prefix="": [],
            read=lambda key: {"status": "closed"} if key == "topic/9500" else None,
        )
        cb, ans = callback(buttons[0][1])
        run(channel._on_aiogram_callback(cb))
        self.assertTrue(ans, "the press was not answered")
        self.assertIn("closed or deleted", _shown(channel).lower())
        self.assertEqual(sent, [])
        cb_stay, ans_stay = callback(buttons[2][1])
        run(channel._on_aiogram_callback(cb_stay))
        self.assertTrue(ans_stay, "the press was not answered")
        self.assertIn("stayed", _shown(channel).lower())

    def test_choice_card_topic_gone_on_send_never_reroutes_to_general(self):
        from unittest import mock
        from swarmly.telegram.channel import TopicGone
        cfg = make_config(limits={"general_turns": "allow", "min_seconds_between_messages": 0})
        channel, bot = channel_with(
            Scripted("NEW_TOPIC: #945 review\n@CodexBot review #945."), config=cfg)
        channel.topics.remember(GROUP, 9500, "Swarmly Theme 4")
        channel.state_link.topic_for_refs = self.linked({"#945": (GROUP, 9500)})
        run(channel.handle_event(ask("@HermesBot review #945", thread_id=9400, message_id=7)))
        buttons = flatten(bot.sent[0]["reply_markup"])

        sent_threads = []
        async def fail_gone(text, reply_to=None, chat_id=None, on_attempt=None,
                            return_message_id=False, allow_when_frozen=False,
                            address_peers=True, thread_id=None, silent=False, notice=False):
            sent_threads.append((thread_id, text))
            if thread_id == 9500:
                raise TopicGone("thread deleted")
            return None
        channel._send_locked = fail_gone
        channel._send_rest_in_general = mock.AsyncMock()

        cb, ans = callback(buttons[0][1])
        run(channel._on_aiogram_callback(cb))
        self.assertTrue(ans, "the press was not answered")
        self.assertIn("closed or deleted", _shown(channel).lower())
        channel._send_rest_in_general.assert_not_called()
        self.assertFalse(any(tid is None for tid, _ in sent_threads), sent_threads)
        self.assertFalse(any("continued in" in txt for _, txt in sent_threads), sent_threads)


if __name__ == "__main__":
    unittest.main()
