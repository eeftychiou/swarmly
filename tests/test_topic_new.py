"""``/topic new <title> [project]`` and its dashboard twin (#820).

Acceptance: the admin opens a topic, orphan or bound to the named active project, through the
same open path an Open tap on a card uses (first message names project, folder and agents; no
model turn); unknown/inactive project, missing title and non-admin are refused and change
nothing; the hourly cap applies; a dashboard button does the same and records the action.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from swarmly.state import keys as K
from swarmly.telegram import webui
from swarmly.telegram.control_press import PressPolicy, parse_note
from swarmly.telegram.wire import Envelope, MessageType, format_message
from swarmly.telegram.desk.actions import DeskActions
from swarmly.telegram.projects import parse_store_topics
from tests.aio import run
from tests.test_desk_web import ADMIN_ID as DESK_ADMIN_ID, desk_config, real_state
from tests.test_state_store import Clock as StoreClock, FakeGroup
from tests.test_swarm_projects import _make_store_channel
from tests.test_telegram_channel import ADMIN_ID, GROUP, event, make_channel, make_config
from tests.test_topic_open import MAX_TOPICS_PER_HOUR, Scripted, TopicBot, ask, drain

DESK_ID = 9


def admin(text, **kw):
    return event(text, author_id=ADMIN_ID, username="admin", is_bot=False, **kw)


def _fake_git(calls):
    def git(path, *args, **kwargs):
        calls.append((path, args, kwargs))
        if args and args[0] == "clone":
            target = Path(path) / args[-1]
            target.mkdir(parents=True, exist_ok=True)
            (target / ".git" / "info").mkdir(parents=True, exist_ok=True)
            return 0, ""
        if args and args[0] == "worktree" and len(args) >= 3 and args[1] == "add":
            target = Path(path) / args[2]
            target.mkdir(parents=True, exist_ok=True)
            (target / ".git").write_text("gitdir: fake\n", encoding="utf-8")
            return 0, ""
        return 0, ""
    return git


class TopicNewCase(unittest.TestCase):
    def channel(self, *, projects=None, alias="Hermes", bot_name="HermesBot"):
        channel = make_channel(make_config(
            agent={"alias": alias, "name": bot_name, "admin_user_id": ADMIN_ID},
            projects=projects or {},
        ), adapter=Scripted("a model turn must not run"))
        channel.is_coordinator = lambda *a, **k: True
        channel.bot = TopicBot()
        self.sent = []
        original_send = channel.send

        async def capture(text, reply_to_message_id=None, **kw):
            result = await original_send(text, reply_to_message_id, **kw)
            self.sent.append((text, kw, result))
            return result
        channel.send = capture
        return channel

    def say(self, channel, text, *, member=ADMIN_ID, **kw):
        async def go():
            result = await channel.handle_event(event(
                text, author_id=member, username="admin", is_bot=False,
                thread_id=kw.get("thread_id"), message_id=kw.get("message_id", 1)))
            await drain(channel)
            return result
        return run(go())


class TestTheCommandOpensTopics(TopicNewCase):
    def test_new_opens_an_orphan_topic_without_a_project_or_turn(self):
        channel = self.channel()
        self.say(channel, "/topic new Standup")
        self.assertEqual(channel.bot.created, [(GROUP, "Hermes: Standup")])
        self.assertIsNone(channel.router.project_for(GROUP, 41))
        self.assertEqual(channel.adapter.seen, [], "opening a topic ran a model turn")
        replies = [text for text, kw, result in self.sent
                   if kw.get("thread_id") is None and result is not None]
        self.assertTrue(any("/topic new Standup" in t or "Standup" in t for t in replies),
                        replies)
        first = [text for text, kw, result in self.sent if kw.get("thread_id") == 41]
        self.assertTrue(first, "the new topic got no first message")

    def test_a_multiword_orphan_title_needs_no_quotes(self):
        channel = self.channel()
        self.say(channel, "/topic new Fix the CI")
        self.assertEqual(channel.bot.created, [(GROUP, "Hermes: Fix the CI")])
        self.assertIsNone(channel.router.project_for(GROUP, 41))

    def test_new_binds_the_named_project_and_names_project_folder_agents(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel = _make_store_channel(
                tmp_dir=Path(tmp), alias="Hermes", bot_name="HermesBot",
                role="coordinator", group=FakeGroup(StoreClock()),
                workspace={"root": tmp}, fake_add_clone=False,
            )
            channel.is_coordinator = lambda *a, **k: True
            channel.bot = TopicBot()
            calls = []
            channel._sandbox_git = lambda: _fake_git(calls)
            self.sent = []
            original_send = channel.send

            async def capture(text, reply_to_message_id=None, **kw):
                result = await original_send(text, reply_to_message_id, **kw)
                self.sent.append((text, kw, result))
                return result
            channel.send = capture

            async def go():
                await channel.state_link.store.start()
                await channel.state_link.store.claim_lease(10 ** 6)
                await channel.handle_event(admin("/project new presshub org/presshub", message_id=1))
                await channel.handle_event(admin(
                    "/project assign presshub Hermes coordinator", message_id=2))
                await channel.handle_event(admin(
                    "/topic new Review the CI presshub", message_id=3))
                await drain(channel)

            run(go())
            self.assertEqual(channel.bot.created, [(GROUP, "Hermes: Review the CI")])
            project = channel.router.project_for(GROUP, 41)
            self.assertIsNotNone(project, "the topic was not bound to presshub")
            self.assertEqual(project.key, "presshub")
            record = channel.state_link.store.read(K.project("presshub"))
            self.assertIn((None, 41), parse_store_topics(record.get("topics")))
            first = "\n".join(text for text, kw, result in self.sent
                              if kw.get("thread_id") == 41 and result is not None)
            self.assertIn("presshub", first)
            self.assertIn("topic-41", first)                  # the folder
            self.assertIn("Hermes", first)                    # the agents

    def test_unknown_project_is_refused_and_nothing_opens(self):
        channel = self.channel()
        self.say(channel, "/topic new Standup ghost")
        self.assertEqual(channel.bot.created, [])
        self.assertTrue(any("Unknown project 'ghost'" in text for text, *_ in self.sent),
                        self.sent)

    def test_inactive_project_is_refused_and_nothing_opens(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel = _make_store_channel(
                tmp_dir=Path(tmp), alias="Hermes", bot_name="HermesBot",
                role="coordinator", group=FakeGroup(StoreClock()),
                workspace={"root": tmp}, fake_add_clone=True,
            )
            channel.is_coordinator = lambda *a, **k: True
            channel.bot = TopicBot()
            channel._test_sender.sent.clear()
            self.sent = []
            original_send = channel.send

            async def capture(text, reply_to_message_id=None, **kw):
                result = await original_send(text, reply_to_message_id, **kw)
                self.sent.append((text, kw, result))
                return result
            channel.send = capture

            async def go():
                await channel.state_link.store.start()
                await channel.state_link.store.claim_lease(10 ** 6)
                await channel.handle_event(admin("/project new presshub org/presshub", message_id=1))
                await channel.handle_event(admin("/project pause presshub", message_id=2))
                await channel.handle_event(admin("/topic new Standup presshub", message_id=3))

            run(go())
            self.assertEqual(channel.bot.created, [])
            self.assertFalse(any(text for text, kw, result in self.sent
                                 if kw.get("thread_id") is not None), self.sent)
            self.assertTrue(any("not active" in text or "paused" in text
                                for text, *_ in self.sent + [((s["text"],),) for s in
                                                              channel._test_sender.sent]),
                            self.sent)

    def test_missing_title_is_refused(self):
        channel = self.channel()
        self.say(channel, "/topic new")
        self.assertEqual(channel.bot.created, [])
        self.assertTrue(any("Usage: /topic new" in text for text, *_ in self.sent),
                        self.sent)

    def test_non_admin_is_refused(self):
        channel = self.channel()
        self.say(channel, "/topic new Standup", member=9876543210)
        self.assertEqual(channel.bot.created, [])
        self.assertTrue(any("only the admin" in text for text, *_ in self.sent),
                        self.sent)

    def test_the_hourly_cap_is_enforced(self):
        channel = self.channel()
        channel._topics_opened = [channel._clock()] * MAX_TOPICS_PER_HOUR
        self.say(channel, "/topic new Standup")
        self.assertEqual(channel.bot.created, [])
        self.assertTrue(any("last hour" in text for text, *_ in self.sent), self.sent)

    def test_bare_topic_help_names_the_new_command(self):
        channel = self.channel()
        self.say(channel, "/topic")
        self.assertTrue(any("/topic new <title> [project]" in text for text, *_ in self.sent),
                        self.sent)


class TestTheDashboardButton(TopicNewCase):
    def test_a_control_press_opens_through_the_same_path_and_records_it(self):
        channel = self.channel()
        first = run(channel.dashboard_action({"action": "topic.new", "value": "Standup"}))
        self.assertEqual(first.get("verdict"), "confirm", first)
        self.assertTrue(first.get("confirm"), first)
        second = run(channel.dashboard_action({"code": first["confirm"]}))
        self.assertTrue(second["ok"], second)
        self.assertEqual(channel.bot.created, [(GROUP, "Hermes: Standup")])
        notes = [text for text, *_ in self.sent
                 if "CONTROL topic.new" in text and "intent=CONTROL" in text]
        self.assertEqual(len(notes), 1, self.sent)

    def test_the_desk_page_offers_the_button_and_sends_a_recorded_note(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = real_state(tmp)
            run(state.start())
            notes = []

            async def send_note(text):
                notes.append(text)
            actions = DeskActions(desk_config(tmp), state=state, send_note=send_note)
            rows = {row["action"]: row for row in actions.controls()["controls"]}
            self.assertIn("topic.new", rows)
            self.assertEqual(rows["topic.new"]["where"], "topic")
            self.assertTrue(rows["topic.new"]["typed"])
            self.assertIn('controlsFor(state, "topic"', webui.APP_JS)
            # A valid create asks twice, then sends the note the coordinator applies.
            self.assertTrue(run(actions.act(
                {"action": "project.add", "value": "org/presshub presshub"}))["ok"])
            first = run(actions.act({"action": "topic.new", "value": "Standup presshub"}))
            self.assertEqual(first.get("verdict"), "confirm", first)
            second = run(actions.act({"code": first["confirm"]}))
            self.assertTrue(second["ok"], second)
            self.assertEqual(len(notes), 1, notes)
            note = parse_note(notes[0])
            self.assertIsNotNone(note)
            self.assertEqual(note.action, "topic.new")
            self.assertEqual(note.target, "*")
            self.assertEqual(note.by, str(DESK_ADMIN_ID))

    def test_the_desk_refuses_bad_input_saying_why_and_records_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = real_state(tmp)
            run(state.start())
            notes = []

            async def send_note(text):
                notes.append(text)
            actions = DeskActions(desk_config(tmp), state=state, send_note=send_note)
            run(actions.act({"action": "project.add", "value": "org/presshub presshub"}))
            run(actions.act({"action": "project.pause", "target": "presshub"}))
            for value, phrase in (("", "Usage: /topic new"),
                                  ("Standup ghost", "Unknown project"),
                                  ("Standup presshub", "not active")):
                answer = run(actions.act({"action": "topic.new", "value": value}))
                self.assertFalse(answer.get("ok"), (value, answer))
                self.assertIn(phrase, answer.get("text", ""), (value, answer))
            self.assertEqual(notes, [])

    def test_a_worker_applies_the_note_through_the_same_open_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = real_state(tmp)
            run(state.start())
            notes = []

            async def send_note(text):
                notes.append(text)
            actions = DeskActions(desk_config(tmp), state=state, send_note=send_note)
            first = run(actions.act({"action": "topic.new",
                                     "value": '"Fix the CI"'}))
            self.assertEqual(first.get("verdict"), "confirm", first)
            self.assertTrue(run(actions.act({"code": first["confirm"]}))["ok"])
            worker = make_channel(make_config(
                agent={"alias": "Hermes", "name": "HermesBot",
                       "admin_user_id": DESK_ADMIN_ID},
                desk={"user_id": DESK_ID},
            ), adapter=Scripted("no turn"))
            worker.is_coordinator = lambda *a, **k: True
            worker.bot = TopicBot()
            applied = []

            async def go():
                applied.append(worker.apply_control_note(
                    notes[0], sender="SwarmDeskBot", author_id=DESK_ID))
                await drain(worker)
            run(go())
            self.assertNotIn("refused", applied[0])
            self.assertEqual(worker.bot.created, [(GROUP, "Hermes: Fix the CI")])


    def test_a_non_coordinator_ignores_the_desk_note(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = real_state(tmp)
            run(state.start())
            notes = []

            async def send_note(text):
                notes.append(text)
            actions = DeskActions(desk_config(tmp), state=state, send_note=send_note)
            first = run(actions.act({"action": "topic.new", "value": "Standup"}))
            self.assertTrue(run(actions.act({"code": first["confirm"]}))["ok"])
            worker = make_channel(make_config(
                agent={"alias": "Hermes", "name": "HermesBot",
                       "admin_user_id": DESK_ADMIN_ID},
                desk={"user_id": DESK_ID},
            ), adapter=Scripted("no turn"))
            worker.is_coordinator = lambda *a, **k: False
            worker.bot = TopicBot()
            applied = []

            async def go():
                applied.append(worker.apply_control_note(
                    notes[0], sender="SwarmDeskBot", author_id=DESK_ID))
                await drain(worker)
            run(go())
            self.assertIn("ignored", applied[0])
            self.assertEqual(worker.bot.created, [])


class TestTopicNewCarriedNotes(TopicNewCase):
    def test_the_first_message_shows_the_folder_relative_to_cwd(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "presshub").mkdir()
            channel = self.channel(projects={
                "presshub": {"repo": "org/presshub", "cwd": str(root / "presshub"),
                             "topics": [], "worktrees": True,
                             "members": {"Hermes": {"roles": ["coordinator"]}}}})
            channel.config.adapter.cwd = str(root)
            channel._shared_cwd = lambda: root.resolve()
            self.say(channel, "/topic new Review presshub")
            first = "\n".join(text for text, kw, result in self.sent
                               if kw.get("thread_id") == 41 and result is not None)
            self.assertIn("Folder: presshub/.swarmly-worktrees/topic-41.", first)
            self.assertNotIn(str(root), first)

    def test_a_topic_new_note_from_a_coordinator_or_peer_is_refused(self):
        channel = self.channel()
        channel.config.identity.admin_user_id = ADMIN_ID
        channel.is_coordinator = lambda *a, **k: False
        channel.current_coordinator = lambda: "Claudebot"
        line = PressPolicy.log_line("topic.new", "*", str(ADMIN_ID), 1.0, done=True,
                                    value="Standup")
        for sender, author_id in (("Claudebot", 555), ("Codex", 556),
                                  ("Claudebot", None), ("Codex", None)):
            with self.subTest(sender=sender, author_id=author_id):
                said = channel.apply_control_note(line, sender=sender,
                                                  author_id=author_id)
                self.assertIn("refused", said)
        self.assertEqual(channel.bot.created, [])


if __name__ == "__main__":
    unittest.main()
