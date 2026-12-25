"""#884: a topic with no project runs no development work; binding prepares its worktree.

Acceptance: an unbound topic refuses an ASSIGN to a developer, a WAIT line and a direct
development request, and points to ``/project bind``; it still answers a question. Binding a
topic creates its worktree and starts its dev environment before the first turn, so the first
dev turn runs in the topic worktree. ``/topic link <project>`` is an alias of ``/project
bind <project>``. A bare ``#N`` in a topic whose links name one repo resolves in that repo.
"""

from __future__ import annotations

import tempfile
import types
import unittest
from pathlib import Path

from swarmly.telegram.adapters import EchoAdapter
from swarmly.telegram.adapters.base import AdapterReply
from swarmly.telegram.projects import parse_store_topics
from swarmly.state import keys as K
from tests.aio import run
from tests.test_state_store import Clock as StoreClock, FakeGroup
from tests.test_swarm_projects import _make_store_channel
from tests.test_telegram_channel import ADMIN_ID, GROUP, event, make_channel, make_config

UNBOUND_LINE = "This topic isn't part of a project"


class Recording(EchoAdapter):
    """An adapter that records the prompts it got and replies from a script."""

    def __init__(self, *replies: str):
        super().__init__("Hermes")
        self.replies = list(replies)
        self.seen = []

    async def respond(self, message):
        self.seen.append(message)
        return AdapterReply(text=self.replies.pop(0) if self.replies else "ok")


def admin(text, *, thread_id, message_id=1):
    return event(text, author_id=ADMIN_ID, username="admin", is_bot=False,
                 thread_id=thread_id, message_id=message_id)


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


class TopicBot:
    def __init__(self, thread_id=41):
        self.thread_id = thread_id
        self.created = []

    async def create_forum_topic(self, chat_id, name):
        self.created.append((chat_id, name))
        return types.SimpleNamespace(message_thread_id=self.thread_id)


class TestUnboundTopicGate(unittest.TestCase):
    def channel(self, root: Path, *, role="developer", replies=("answer",)):
        recording = Recording(*replies)
        channel = make_channel(
            make_config(agent={"role": role},
                        peers={"Claude": "ClaudeBot"},
                        adapter={"type": "echo", "cwd": str(root)}),
            adapter=recording)
        channel.bot = object()
        return channel, recording

    def test_an_unbound_topic_refuses_an_assign_to_a_developer(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            channel, recording = self.channel(root)
            run(channel.handle_event(event(
                "ASSIGN: @Hermes #12 as developer", author_id=555,
                username="ClaudeBot", is_bot=True, thread_id=42, message_id=1)))
            self.assertEqual(recording.seen, [], "an unbound topic ran a developer turn")
            self.assertFalse((root / "_scratch").exists(),
                             "a refused turn created a _scratch folder")
            sent = [s["text"] for s in channel._test_sender.sent]
            self.assertTrue(any(UNBOUND_LINE in text for text in sent), sent)

    def test_an_unbound_topic_refuses_a_direct_development_request(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            channel, recording = self.channel(root)
            run(channel.handle_event(admin("@HermesBot work on #866 and #875",
                                           thread_id=42)))
            self.assertEqual(recording.seen, [], "an unbound topic ran a development turn")
            self.assertFalse((root / "_scratch").exists(),
                             "a refused turn created a _scratch folder")
            sent = [s["text"] for s in channel._test_sender.sent]
            self.assertTrue(any(UNBOUND_LINE in text for text in sent), sent)

    def test_an_unbound_topic_still_answers_a_question(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            channel, recording = self.channel(root, replies=("It opens a topic.",))
            run(channel.handle_event(admin("@HermesBot what does /topic new do?",
                                           thread_id=42)))
            self.assertEqual(len(recording.seen), 1, "an unbound topic did not answer a question")
            sent = [s["text"] for s in channel._test_sender.sent]
            self.assertTrue(any("It opens a topic." in text for text in sent), sent)
            self.assertFalse(any(UNBOUND_LINE in text for text in sent), sent)

    def test_an_unbound_topic_refuses_an_unknown_slash_command(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            channel, recording = self.channel(root, role="coordinator")
            run(channel.handle_event(admin(
                "/foo@HermesBot implement #12", thread_id=42, message_id=1)))
            self.assertEqual(recording.seen, [], "unknown /foo slipped past unbound gate")
            sent = [s["text"] for s in channel._test_sender.sent]
            self.assertTrue(any(UNBOUND_LINE in text for text in sent), sent)

    def test_an_unbound_topic_refuses_chat_phrased_work_requests(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            channel, recording = self.channel(root, role="coordinator")
            run(channel.handle_event(admin(
                "@HermesBot can you implement #12", thread_id=42, message_id=1)))
            run(channel.handle_event(admin(
                "@HermesBot hi, fix #12", thread_id=42, message_id=2)))
            run(channel.handle_event(admin(
                "@HermesBot can you review #12", thread_id=42, message_id=3)))
            run(channel.handle_event(admin(
                "@HermesBot hi, test #12", thread_id=42, message_id=4)))
            run(channel.handle_event(admin(
                "@HermesBot can you check #12", thread_id=42, message_id=5)))
            self.assertEqual(recording.seen, [],
                             "chat-phrased work request slipped past unbound gate")
            sent = [s["text"] for s in channel._test_sender.sent]
            self.assertEqual(sum(1 for text in sent if UNBOUND_LINE in text), 5, sent)

    def test_known_commands_including_bus_are_not_refused_in_unbound_topics(self):
        from swarmly.telegram.commands import HIDDEN_COMMANDS, MENU_COMMANDS
        with tempfile.TemporaryDirectory() as tmp:
            channel, recording = self.channel(Path(tmp), role="developer")
            for name, _ in MENU_COMMANDS:
                self.assertTrue(channel._is_known_command(name), name)
            for name in HIDDEN_COMMANDS:
                self.assertTrue(channel._is_known_command(name), name)
            for name in ("monitor", "monitor_turns_per_hour", "unquarantine"):
                self.assertTrue(channel._is_known_command(name), name)
            run(channel.handle_event(admin(
                "/bus@HermesBot status", thread_id=42, message_id=1)))
            self.assertEqual(recording.seen, [])
            sent = [s["text"] for s in channel._test_sender.sent]
            self.assertFalse(any(UNBOUND_LINE in text for text in sent), sent)

    def test_a_coordinator_assign_line_is_refused_and_removed_from_the_reply(self):
        with tempfile.TemporaryDirectory() as d1, tempfile.TemporaryDirectory() as ws:
            channel = _make_store_channel(
                tmp_dir=Path(d1), alias="Hermes", bot_name="HermesBot", role="coordinator",
                group=FakeGroup(StoreClock()), workspace={"root": ws}, fake_add_clone=False)
            channel.is_coordinator = lambda **_kw: True
            recording = Recording("ASSIGN: @Codex #12 as developer")
            channel._topic_adapter = lambda workdir, suffix: recording

            async def go():
                await channel.state_link.store.start()
                await channel.state_link.store.claim_lease(10 ** 6)
                await channel.handle_event(admin("@HermesBot hello", thread_id=42,
                                                 message_id=1))

            run(go())
            texts = [s["text"] for s in channel._test_sender.sent]
            self.assertTrue(any(UNBOUND_LINE in text for text in texts), texts)
            self.assertFalse(any("ASSIGN:" in text for text in texts), texts)
            topic = channel.state_link.store.read(K.topic(42)) or {}
            self.assertFalse(any(link.get("assignees") for link in topic.get("links") or []),
                             topic)

    def test_an_unaddressed_brief_gets_no_line_from_a_non_coordinator(self):
        # Live, 20 Dec: a person's brief to the topic (no @handle) drew the unbound line
        # from every bot; only the coordinator answers a message that addresses nobody.
        brief = "Start merge gate round 1: one PR per slice, merge #542 then #539."
        with tempfile.TemporaryDirectory() as tmp:
            channel, recording = self.channel(Path(tmp), role="developer")
            channel._answers_for_swarm = lambda: False
            run(channel.handle_event(admin(brief, thread_id=42, message_id=1)))
            self.assertEqual(recording.seen, [])
            sent = [s["text"] for s in channel._test_sender.sent]
            self.assertFalse(any(UNBOUND_LINE in text for text in sent), sent)
        with tempfile.TemporaryDirectory() as tmp:
            channel, recording = self.channel(Path(tmp), role="coordinator")
            channel._answers_for_swarm = lambda: True
            run(channel.handle_event(admin(brief, thread_id=42, message_id=1)))
            self.assertEqual(recording.seen, [])
            sent = [s["text"] for s in channel._test_sender.sent]
            self.assertEqual(sum(1 for text in sent if UNBOUND_LINE in text), 1, sent)

    def test_the_coordinator_leaves_the_line_to_the_bot_a_person_named(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel, recording = self.channel(Path(tmp), role="coordinator")
            channel._answers_for_swarm = lambda: True
            run(channel.handle_event(admin("@ClaudeBot fix #12", thread_id=42,
                                           message_id=1)))
            sent = [s["text"] for s in channel._test_sender.sent]
            self.assertFalse(any(UNBOUND_LINE in text for text in sent), sent)

    def test_a_peer_bind_in_the_store_routes_before_the_next_heartbeat(self):
        # Live, 20 Dec: Claudebot bound the topic, and the peers still called it unbound
        # because their router was only rebuilt on the heartbeat.
        with tempfile.TemporaryDirectory() as d1, tempfile.TemporaryDirectory() as ws:
            group = FakeGroup(StoreClock())
            peer = _make_store_channel(
                tmp_dir=Path(d1), alias="Hermes", bot_name="HermesBot", role="developer",
                group=group, workspace={"root": ws})

            async def go():
                await peer.state_link.store.start()
                await peer.state_link.store.claim_lease(10 ** 6)
                self.assertTrue(peer._unbound_topic(GROUP, 42))
                await peer.state_link.store.write(
                    K.project("app"), {"repo": "org/app", "topics": [42], "enabled": True})
                self.assertFalse(peer._unbound_topic(GROUP, 42),
                                 "a bound topic still read as unbound")

            run(go())

    def test_an_unbound_topic_refuses_a_wait_line(self):
        from swarmly.telegram import owed as ow
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            channel = make_channel(make_config(agent={"role": "coordinator"}))
            channel.bot = object()
            store = ow.OwedStore("Hermes", state_dir=root, clock=lambda: 1000.0)
            channel.owed_store = lambda: store
            ev = event("anything", thread_id=42, message_id=1)
            said = channel.apply_wait_lines("WAIT ci #866 head abc1234", ev)
            self.assertEqual(store.load(), [], "an unbound topic recorded a WAIT row")
            self.assertIn(UNBOUND_LINE, said)
            self.assertIn("/project bind", said)
            self.assertNotIn("WAIT ci", said)


class TestBindPreparesTopic(unittest.TestCase):
    def _channel(self, tmp_dir: Path, ws: str):
        channel = _make_store_channel(
            tmp_dir=tmp_dir, alias="Hermes", bot_name="HermesBot", role="developer",
            group=FakeGroup(StoreClock()), workspace={"root": ws}, fake_add_clone=False)
        channel.is_coordinator = lambda **_kw: True
        calls = []
        channel._sandbox_git = lambda: _fake_git(calls)
        return channel, calls

    def test_bind_creates_the_worktree_and_dev_env_before_the_first_turn(self):
        with tempfile.TemporaryDirectory() as d1, tempfile.TemporaryDirectory() as ws:
            channel, calls = self._channel(Path(d1), ws)
            workdirs = []
            original = channel._with_dev_env

            async def spy(incoming, workdir, event=None):
                workdirs.append(str(Path(workdir).resolve()))
                return await original(incoming, workdir, event=event)

            channel._with_dev_env = spy
            worktree = Path(ws) / "presshub" / ".swarmly-worktrees" / "topic-42"

            async def go():
                await channel.state_link.store.start()
                await channel.state_link.store.claim_lease(10 ** 6)
                await channel.handle_event(admin(
                    "/project new presshub eeftychiou/presshub", thread_id=50, message_id=1))
                await channel.handle_event(admin(
                    "/project assign presshub Hermes coordinator", thread_id=50, message_id=2))
                await channel.handle_event(admin(
                    "/project bind presshub", thread_id=42, message_id=3))
                self.assertTrue((worktree / ".git").exists(),
                                "binding did not create the topic worktree")
                self.assertIn(str(worktree.resolve()), workdirs,
                              "binding did not prepare the topic's dev environment")
                self.assertEqual(channel._workdir_for(GROUP, 42).resolve(),
                                 worktree.resolve())
                await channel.handle_event(admin(
                    "@HermesBot implement #12", thread_id=42, message_id=4))
                self.assertTrue(
                    any(Path(a.settings.cwd).resolve() == worktree.resolve()
                        for a in channel._project_adapters.values()),
                    "the first dev turn did not run in the topic worktree")

            run(go())
            sent = [s["text"] for s in channel._test_sender.sent]
            self.assertTrue(any("Bound topic 42 to project 'presshub'" in text
                                for text in sent), sent)
            self.assertEqual(
                Path(channel._adapter_for(GROUP, 42).settings.cwd).resolve(),
                worktree.resolve())

    def test_topic_new_prepares_the_worktree_and_dev_env(self):
        with tempfile.TemporaryDirectory() as d1, tempfile.TemporaryDirectory() as ws:
            channel, calls = self._channel(Path(d1), ws)
            channel.bot = TopicBot(41)
            workdirs = []
            original = channel._with_dev_env

            async def spy(incoming, workdir, event=None):
                workdirs.append(str(Path(workdir).resolve()))
                return await original(incoming, workdir, event=event)

            channel._with_dev_env = spy

            async def go():
                await channel.state_link.store.start()
                await channel.state_link.store.claim_lease(10 ** 6)
                await channel.handle_event(admin(
                    "/project new presshub eeftychiou/presshub", thread_id=50, message_id=1))
                await channel.handle_event(admin(
                    "/project assign presshub Hermes coordinator", thread_id=50, message_id=2))
                await channel.handle_event(admin(
                    "/topic new Follow-up presshub", thread_id=50, message_id=3))

            run(go())
            worktree = Path(ws) / "presshub" / ".swarmly-worktrees" / "topic-41"
            self.assertTrue((worktree / ".git").exists())
            self.assertIn(str(worktree.resolve()), workdirs)

    def test_topic_link_is_an_alias_of_project_bind(self):
        with tempfile.TemporaryDirectory() as d1, tempfile.TemporaryDirectory() as ws:
            channel, calls = self._channel(Path(d1), ws)

            async def go():
                await channel.state_link.store.start()
                await channel.state_link.store.claim_lease(10 ** 6)
                await channel.handle_event(admin(
                    "/project new app eeftychiou/app", thread_id=50, message_id=1))
                await channel.handle_event(admin(
                    "/topic link app", thread_id=42, message_id=2))

            run(go())
            record = channel.state_link.store.read(K.project("app"))
            self.assertIn((None, 42), parse_store_topics(record.get("topics")))
            project = channel.router.project_for(GROUP, 42)
            self.assertIsNotNone(project)
            self.assertEqual(project.key, "app")
            worktree = Path(ws) / "app" / ".swarmly-worktrees" / "topic-42"
            self.assertTrue((worktree / ".git").exists(),
                            "/topic link did not create the topic worktree")
            sent = [s["text"] for s in channel._test_sender.sent]
            self.assertTrue(any("Bound topic 42 to project 'app'" in text for text in sent),
                            sent)

    def test_prepare_topic_folder_uses_derived_checkout_when_cwd_unset(self):
        from swarmly.telegram.config import ProjectSettings
        with tempfile.TemporaryDirectory() as d1, tempfile.TemporaryDirectory() as ws:
            channel, _calls = self._channel(Path(d1), ws)
            raw_project = ProjectSettings(
                key="app", repo="eeftychiou/app", cwd="", topics=[(None, 42)], worktrees=True)
            channel.router._git = channel._sandbox_git()
            channel.router.project_for = lambda *_a, **_kw: raw_project
            folder = run(channel._prepare_topic_folder(GROUP, 42))
            expected = Path(ws) / "app" / ".swarmly-worktrees" / "topic-42"
            self.assertIsNotNone(folder)
            self.assertEqual(Path(folder).resolve(), expected.resolve())
            self.assertTrue((expected / ".git").exists())


class TestLinkedRepoFallback(unittest.TestCase):
    def test_a_bare_number_uses_the_one_repo_the_topics_links_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel = _make_store_channel(
                tmp_dir=Path(tmp), alias="Hermes", bot_name="HermesBot",
                projects={"swarmly": {"repo": "eeftychiou/swarmly", "topics": []},
                          "other": {"repo": "eeftychiou/other", "topics": []}},
                group=FakeGroup(StoreClock()))
            channel.is_coordinator = lambda **_kw: True

            async def go():
                await channel.state_link.store.start()
                await channel.state_link.store.claim_lease(10 ** 6)
                await channel.handle_event(admin(
                    "/link https://github.com/eeftychiou/swarmly/issues/866 as work",
                    thread_id=42, message_id=1))
                await channel.handle_event(admin("/link #867 as work",
                                                 thread_id=42, message_id=2))

            run(go())
            data = channel.state_link.store.read(K.topic(42)) or {}
            self.assertIn("https://github.com/eeftychiou/swarmly/issues/867",
                          [link.get("ref") for link in data.get("links") or []])


if __name__ == "__main__":
    unittest.main()
