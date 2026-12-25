"""A new topic opened from a project topic is bound to that project and gets a worktree (#744).

Acceptance: a project created with ``/project new`` defaults to one worktree per topic, and
a new topic opened (``NEW_TOPIC``) from a topic bound to a project is bound to the same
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
                await channel.state_link.store.claim_lease(10 ** 6)
                await channel.handle_event(event(
                    "/project new presshub eeftychiou/presshub",
                    author_id=ADMIN_ID, username="admin", is_bot=False,
                    thread_id=50, message_id=1,
                ))
                await channel.handle_event(event(
                    "/project bind presshub",
                    author_id=ADMIN_ID, username="admin", is_bot=False,
                    thread_id=50, message_id=2,
                ))

            run(go())
            record = channel.state_link.store.read(K.project("presshub"))
            self.assertTrue(record.get("worktrees"),
                            "a project created by /project new should default to worktrees")
            self.assertTrue((Path(ws) / "presshub" / ".git").is_dir())

    def test_new_topic_from_project_topic_is_bound_and_gets_a_worktree(self):
        with tempfile.TemporaryDirectory() as d1, tempfile.TemporaryDirectory() as ws:
            channel = self._channel(Path(d1), ws, FakeGroup(StoreClock()))

            async def go():
                await channel.state_link.store.start()
                await channel.state_link.store.claim_lease(10 ** 6)
                await channel.handle_event(event(
                    "/project new presshub eeftychiou/presshub",
                    author_id=ADMIN_ID, username="admin", is_bot=False,
                    thread_id=50, message_id=1,
                ))
                await channel.handle_event(event(
                    "/project bind presshub",
                    author_id=ADMIN_ID, username="admin", is_bot=False,
                    thread_id=50, message_id=2,
                ))
                await channel._open_topic(
                    event("open a follow-up", author_id=ADMIN_ID, username="admin",
                          is_bot=False, thread_id=50, message_id=3),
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
                await channel.state_link.store.claim_lease(10 ** 6)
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
                await channel.state_link.store.claim_lease(10 ** 6)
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


    def test_general_request_naming_a_project_binds_the_new_topic(self):
        # Live, 16 Dec: "@reasonix_dd_bot Start a new topic to work on project presshub" in
        # General opened a topic bound to nothing, which ran in the swarmly checkout.
        with tempfile.TemporaryDirectory() as d1, tempfile.TemporaryDirectory() as ws:
            press = str(Path(ws) / "presshub")
            channel = self._channel(
                Path(d1), ws, FakeGroup(StoreClock()),
                projects={"presshub": {"repo": "eeftychiou/presshub", "cwd": press,
                                       "topics": [60]},
                          "swarmly": {"repo": "eeftychiou/swarmly",
                                      "cwd": str(Path(ws) / "swarmly"), "topics": [70]}},
            )

            async def go():
                await channel.state_link.store.start()
                await channel.state_link.store.claim_lease(10 ** 6)
                await channel._open_topic(
                    event("@HermesBot Start a new topic to work on project presshub",
                          author_id=ADMIN_ID, username="admin", is_bot=False,
                          thread_id=None, message_id=2),
                    "Start a new topic to work on project presshub",
                    "Request from @admin in General:\n\nStart a new topic to work on "
                    "project presshub",
                )

            run(go())
            project = channel.router.project_for(GROUP, 41)
            self.assertIsNotNone(project, "the new topic was left unbound")
            self.assertEqual(project.key, "presshub")
            self.assertTrue((Path(press) / ".swarmly-worktrees" / "topic-41" / ".git").exists())

    def test_general_request_naming_no_known_project_stays_unbound(self):
        with tempfile.TemporaryDirectory() as d1, tempfile.TemporaryDirectory() as ws:
            channel = self._channel(
                Path(d1), ws, FakeGroup(StoreClock()),
                projects={"app": {"repo": "org/app", "cwd": str(Path(ws) / "app"),
                                  "topics": [50]}},
            )

            async def go():
                await channel.state_link.store.start()
                await channel.state_link.store.claim_lease(10 ** 6)
                await channel._open_topic(
                    event("start work on project presshub", author_id=ADMIN_ID,
                          username="admin", is_bot=False, thread_id=None, message_id=2),
                    "start work on project presshub", "Request: start work on presshub",
                )

            run(go())
            self.assertIsNone(channel.router.project_for(GROUP, 41))

    def test_new_topic_for_another_repo_binds_there_without_the_source_plan(self):
        # Live, 16 Dec: a swarmly fix (#744) opened from the presshub topic carried the
        # presshub plan, and every bot in it read the swarmly work as presshub work.
        with tempfile.TemporaryDirectory() as d1, tempfile.TemporaryDirectory() as ws:
            swarm = str(Path(ws) / "swarmly")
            channel = self._channel(
                Path(d1), ws, FakeGroup(StoreClock()),
                projects={"presshub": {"repo": "eeftychiou/presshub",
                                       "cwd": str(Path(ws) / "presshub"), "topics": [50]},
                          "swarmly": {"repo": "eeftychiou/swarmly", "cwd": swarm,
                                      "topics": [70]}},
            )
            channel._plan_copy = lambda _e: "The task: work on presshub settings epic #232"
            sent = []
            original_send = channel.send

            async def send(text, **kw):
                sent.append((kw.get("thread_id"), text))
                return await original_send(text, **kw)
            channel.send = send

            async def go():
                await channel.state_link.store.start()
                await channel.state_link.store.claim_lease(10 ** 6)
                await channel._open_topic(
                    event("fix the binding first", author_id=ADMIN_ID, username="admin",
                          is_bot=False, thread_id=50, message_id=2),
                    "eeftychiou/swarmly#744 topic binding",
                    "@CodexBot take eeftychiou/swarmly#744",
                )

            run(go())
            project = channel.router.project_for(GROUP, 41)
            self.assertEqual(project.key, "swarmly")
            briefs = [t for tid, t in sent if tid == 41]
            self.assertTrue(briefs)
            self.assertFalse(any("settings epic" in t for t in briefs),
                             "another project's plan was copied into the new topic")
            self.assertTrue(any("eeftychiou/presshub" in t for t in briefs))

    def test_new_topic_naming_another_project_by_word_stays_in_source_project(self):
        with tempfile.TemporaryDirectory() as d1, tempfile.TemporaryDirectory() as ws:
            channel = self._channel(
                Path(d1), ws, FakeGroup(StoreClock()),
                projects={"presshub": {"repo": "eeftychiou/presshub",
                                       "cwd": str(Path(ws) / "presshub"), "topics": [50]},
                          "swarmly": {"repo": "eeftychiou/swarmly",
                                      "cwd": str(Path(ws) / "swarmly"), "topics": [70]}},
            )

            async def go():
                await channel.state_link.store.start()
                await channel.state_link.store.claim_lease(10 ** 6)
                await channel._open_topic(
                    event("follow-up", author_id=ADMIN_ID, username="admin",
                          is_bot=False, thread_id=50, message_id=2),
                    "Follow-up", "@CodexBot the swarmly bot reported #12; take it",
                )

            run(go())
            self.assertEqual(channel.router.project_for(GROUP, 41).key, "presshub")

if __name__ == "__main__":       # pragma: no cover
    unittest.main()
