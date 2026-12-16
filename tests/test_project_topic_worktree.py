"""A new topic opened from a project topic is bound to that project and gets a worktree (#744).

Acceptance: a project added with ``/project add`` defaults to one worktree per topic, and a
new topic opened (``NEW_TOPIC``) from a topic bound to a project is bound to the same
project and gets its own worktree under the project folder, automatically. Config-only
projects bind the new topic through a new store record.
"""

from __future__ import annotations

import tempfile
import types
import unittest
from pathlib import Path

from swarmly.state import keys as K
from swarmly.telegram.projects import parse_store_topics
from tests.aio import run
from tests.test_state_store import Clock as StoreClock, FakeGroup
from tests.test_swarm_projects import _make_store_channel
from tests.test_telegram_channel import ADMIN_ID, GROUP, event


class TopicBot:
    def __init__(self, *thread_ids):
        self.thread_ids = list(thread_ids)
        self.created = []

    async def create_forum_topic(self, chat_id, name):
        self.created.append((chat_id, name))
        thread_id = self.thread_ids.pop(0) if self.thread_ids else 900
        return types.SimpleNamespace(message_thread_id=thread_id)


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


class TestProjectTopicWorktree(unittest.TestCase):
    def _channel(self, tmp, ws, group, **kwargs):
        channel = _make_store_channel(
            tmp_dir=tmp, alias="Hermes", bot_name="HermesBot", role="developer",
            group=group, workspace={"root": ws}, fake_add_clone=False,
            peers={"Codex": "CodexBot"}, **kwargs,
        )
        channel.is_coordinator = lambda **_kw: True
        calls = []
        channel._test_git_calls = calls
        channel._sandbox_git = lambda: _fake_git(calls)
        channel.bot = TopicBot(41)
        return channel

    def test_project_add_defaults_to_one_worktree_per_topic(self):
        with tempfile.TemporaryDirectory() as d1, tempfile.TemporaryDirectory() as ws:
            channel = self._channel(Path(d1), ws, FakeGroup(StoreClock()))

            async def go():
                await channel.state_link.store.start()
                await channel.handle_event(event(
                    "/project add presshub eeftychiou/presshub here",
                    author_id=ADMIN_ID, username="admin", is_bot=False,
                    thread_id=50, message_id=1,
                ))

            run(go())
            record = channel.state_link.store.read(K.project("presshub"))
            self.assertTrue(record.get("worktrees"),
                            "a project added by /project add should default to worktrees")
            self.assertTrue((Path(ws) / "presshub" / ".git").is_dir())

    def test_new_topic_from_project_topic_is_bound_and_gets_a_worktree(self):
        with tempfile.TemporaryDirectory() as d1, tempfile.TemporaryDirectory() as ws:
            channel = self._channel(Path(d1), ws, FakeGroup(StoreClock()))

            async def go():
                await channel.state_link.store.start()
                await channel.handle_event(event(
                    "/project add presshub eeftychiou/presshub here",
                    author_id=ADMIN_ID, username="admin", is_bot=False,
                    thread_id=50, message_id=1,
                ))
                await channel._open_topic(
                    event("open a follow-up", author_id=ADMIN_ID, username="admin",
                          is_bot=False, thread_id=50, message_id=2),
                    "Follow-up work", "@CodexBot take this",
                )

            run(go())
            record = channel.state_link.store.read(K.project("presshub"))
            topics = parse_store_topics(record.get("topics"))
            self.assertIn((None, 50), topics)
            self.assertIn((None, 41), topics)
            project = channel.router.project_for(GROUP, 41)
            self.assertIsNotNone(project)
            self.assertEqual(project.key, "presshub")
            worktree = Path(ws) / "presshub" / ".swarmly-worktrees" / "topic-41"
            self.assertTrue((worktree / ".git").exists(),
                            "the new topic did not get its own worktree")
            self.assertEqual(
                Path(channel._workdir_for(GROUP, 41, create=False)).resolve(),
                worktree.resolve(),
            )

    def test_config_project_new_topic_auto_binds_through_a_store_record(self):
        with tempfile.TemporaryDirectory() as d1, tempfile.TemporaryDirectory() as ws:
            repo = str(Path(ws) / "app")
            channel = self._channel(
                Path(d1), ws, FakeGroup(StoreClock()),
                projects={"app": {"repo": "org/app", "cwd": repo, "topics": [50]}},
            )

            async def go():
                await channel.state_link.store.start()
                await channel._open_topic(
                    event("open a follow-up", author_id=ADMIN_ID, username="admin",
                          is_bot=False, thread_id=50, message_id=2),
                    "Follow-up work", "@CodexBot take this",
                )

            run(go())
            record = channel.state_link.store.read(K.project("app"))
            self.assertIsNotNone(record)
            topics = parse_store_topics(record.get("topics"))
            self.assertIn((None, 50), topics)
            self.assertIn((None, 41), topics)
            worktree = Path(repo) / ".swarmly-worktrees" / "topic-41"
            self.assertTrue((worktree / ".git").exists())

    def test_explicit_worktrees_false_keeps_the_shared_checkout(self):
        with tempfile.TemporaryDirectory() as d1, tempfile.TemporaryDirectory() as ws:
            repo = str(Path(ws) / "app")
            channel = self._channel(
                Path(d1), ws, FakeGroup(StoreClock()),
                projects={"app": {"repo": "org/app", "cwd": repo, "topics": [50],
                                  "worktrees": False}},
            )

            async def go():
                await channel.state_link.store.start()
                await channel._open_topic(
                    event("open a follow-up", author_id=ADMIN_ID, username="admin",
                          is_bot=False, thread_id=50, message_id=2),
                    "Follow-up work", "@CodexBot take this",
                )

            run(go())
            record = channel.state_link.store.read(K.project("app"))
            self.assertEqual(parse_store_topics(record.get("topics")),
                             [(None, 50), (None, 41)])
            self.assertFalse(record.get("worktrees"))
            project = channel.router.project_for(GROUP, 41)
            self.assertEqual(project.key, "app")
            self.assertFalse(project.worktrees)
            self.assertFalse((Path(repo) / ".swarmly-worktrees" / "topic-41").exists())
            self.assertEqual(
                Path(channel._workdir_for(GROUP, 41, create=False)).resolve(),
                Path(repo).resolve(),
            )


if __name__ == "__main__":       # pragma: no cover
    unittest.main()
