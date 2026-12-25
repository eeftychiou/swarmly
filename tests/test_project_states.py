"""Project states: pause, resume, archive and restore (dashboard v2 §5.2, 4.3, #607).

Acceptance: a paused project gets the paused reply and runs nothing; its poll is skipped
(covered with the watcher in test_swarm_projects); its owed rows close on pause/archive; an
archived project is hidden from routing and restore brings it back.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from swarmly.state import keys as K
from tests.aio import run
from tests.test_state_store import Clock as StoreClock, FakeGroup
from tests.test_swarm_projects import _make_store_channel
from tests.test_telegram_channel import ADMIN_ID, GROUP, event


def make_channel(tmp: Path, **kwargs):
    channel = _make_store_channel(tmp_dir=tmp, group=FakeGroup(StoreClock()),
                                  workspace={"root": str(tmp / "ws")}, **kwargs)
    channel.is_coordinator = lambda **_kw: True
    return channel


class ProjectStatesCase(unittest.TestCase):
    def channel(self) -> tuple:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        return make_channel(root), root

    def message(self, text: str, thread: int, message_id: int):
        return event(text, author_id=ADMIN_ID, username="admin", is_bot=False,
                     thread_id=thread, message_id=message_id)


class TestPause(ProjectStatesCase):
    def test_a_paused_project_says_so_once_and_runs_nothing(self):
        channel, _root = self.channel()

        async def go():
            await channel.state_link.store.start()
            await channel.state_link.store.claim_lease(10 ** 6)
            await channel.handle_event(self.message("/project new app org/app", 50, 1))
            quoted = channel._test_sender.sent[-1]["text"]
            self.assertIn("state=active", quoted)
            await channel.handle_event(self.message("/project bind app", 50, 2))
            await channel.handle_event(self.message("/project pause app", 50, 3))
            paused = channel._test_sender.sent[-1]["text"]
            self.assertIn("Project 'app' paused", paused)
            record = channel.state_link.store.read(K.project("app"))
            self.assertEqual(record.get("state"), "paused")
            self.assertFalse(record.get("enabled"))
            self.assertIsNone(channel.router.project_for(GROUP, 50))
            self.assertEqual(channel.router.disabled_project_for(GROUP, 50).key, "app")

            sent = len(channel._test_sender.sent)
            await channel.handle_event(self.message("@ClaudeBot please pick this up", 50, 4))
            self.assertEqual(len(channel._test_sender.sent), sent + 1)   # the paused notice
            self.assertIn("project app is paused", channel._test_sender.sent[-1]["text"])
            # One notice per pause, not one per message.
            await channel.handle_event(self.message("@ClaudeBot again", 50, 5))
            self.assertEqual(len(channel._test_sender.sent), sent + 1)

        run(go())

    def test_resume_puts_it_back_to_work(self):
        channel, _root = self.channel()

        async def go():
            await channel.state_link.store.start()
            await channel.state_link.store.claim_lease(10 ** 6)
            await channel.handle_event(self.message("/project new app org/app", 50, 1))
            await channel.handle_event(self.message("/project bind app", 50, 2))
            await channel.handle_event(self.message("/project pause app", 50, 3))
            await channel.handle_event(self.message("/project resume app", 50, 4))
            self.assertIn("Project 'app' resumed", channel._test_sender.sent[-1]["text"])
            record = channel.state_link.store.read(K.project("app"))
            self.assertEqual(record.get("state"), "active")
            self.assertTrue(record.get("enabled"))
            self.assertEqual(channel.router.project_for(GROUP, 50).key, "app")

        run(go())


class TestArchive(ProjectStatesCase):
    def test_archived_is_hidden_and_restore_brings_it_back(self):
        channel, _root = self.channel()

        async def go():
            await channel.state_link.store.start()
            await channel.state_link.store.claim_lease(10 ** 6)
            await channel.handle_event(self.message("/project new app org/app", 50, 1))
            await channel.handle_event(self.message("/project bind app", 50, 2))
            await channel.handle_event(self.message("/project archive app", 50, 3))
            self.assertIn("Project 'app' archived", channel._test_sender.sent[-1]["text"])
            record = channel.state_link.store.read(K.project("app"))
            self.assertEqual(record.get("state"), "archived")
            self.assertFalse(record.get("enabled"))
            self.assertIsNone(channel.router.project_for(GROUP, 50))

            # Hidden: a message there is ignored, with no notice at all.
            sent = len(channel._test_sender.sent)
            await channel.handle_event(self.message("@ClaudeBot anybody home?", 50, 4))
            self.assertEqual(len(channel._test_sender.sent), sent)
            self.assertEqual(channel.router.disabled_project_for(GROUP, 50).state, "archived")

            await channel.handle_event(self.message("/project restore app", 50, 5))
            self.assertIn("Project 'app' restored", channel._test_sender.sent[-1]["text"])
            record = channel.state_link.store.read(K.project("app"))
            self.assertEqual(record.get("state"), "active")
            self.assertEqual(channel.router.project_for(GROUP, 50).key, "app")

        run(go())

    def test_archive_keeps_the_repo_topics_and_members(self):
        channel, _root = self.channel()

        async def go():
            await channel.state_link.store.start()
            await channel.state_link.store.claim_lease(10 ** 6)
            await channel.handle_event(self.message("/project new app org/app", 50, 1))
            await channel.handle_event(self.message("/project bind app", 50, 2))
            record = channel.state_link.store.read(K.project("app"))
            record = dict(record, members={"Codex": {"roles": ["developer"]}})
            await channel.state_link.store.write(K.project("app"), record)
            await channel.handle_event(self.message("/project archive app", 50, 3))
            after = channel.state_link.store.read(K.project("app"))
            self.assertEqual(after.get("members"), {"Codex": {"roles": ["developer"]}})
            self.assertEqual(after.get("repo"), "org/app")
            self.assertEqual(after.get("topics"), [50])

        run(go())


class TestTheCommands(ProjectStatesCase):
    def test_unknown_or_missing_keys_are_named(self):
        channel, _root = self.channel()

        async def go():
            await channel.state_link.store.start()
            await channel.state_link.store.claim_lease(10 ** 6)
            await channel.handle_event(self.message("/project pause nope", 50, 1))
            self.assertIn("Unknown project 'nope'", channel._test_sender.sent[-1]["text"])
            await channel.handle_event(self.message("/project pause", 50, 2))
            self.assertIn("Usage: /project pause",
                          channel._test_sender.sent[-1]["text"])

        run(go())


if __name__ == "__main__":
    unittest.main()
