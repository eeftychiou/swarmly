"""Project record v2 (dashboard v2 §5.1, Phase 4.1, #605).

Acceptance: the v2 record round-trips (``state``, ``members``), an old record still reads,
``state`` wins when it disagrees with ``enabled``, and ``/project enable|disable`` write
``state`` (while still writing ``enabled`` for one release).
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from swarmly.state import keys as K
from swarmly.telegram.config import ProjectSettings
from swarmly.telegram.projects import merge_projects, project_to_record
from tests.aio import run
from tests.test_state_store import Clock as StoreClock, FakeGroup
from tests.test_swarm_projects import _make_store_channel
from tests.test_telegram_channel import ADMIN_ID, event, make_config

NOW = "2026-12-10T00:00:00Z"
MEMBERS = {"Claudebot": {"roles": ["coordinator", "reviewer"]},
           "Codex": {"roles": ["developer"]}}


def store_config(**projects):
    return make_config(projects=projects, state={"backend": "telegram"})


class TestTheRecordShape(unittest.TestCase):
    def test_a_new_record_carries_state_and_members(self):
        config = store_config(app={"repo": "org/app", "members": MEMBERS})
        record = project_to_record(config.projects["app"], updated_by="Desk",
                                   updated_at=NOW)
        self.assertEqual(record.get("state"), "active")
        self.assertEqual(record.get("members"), MEMBERS)
        self.assertTrue(record.get("enabled"))          # both, for one release

    def test_a_record_with_state_and_members_round_trips(self):
        config = store_config(app={"repo": "org/app"})
        record = {"repo": "org/app", "enabled": True, "state": "paused",
                  "topics": [], "members": MEMBERS, "updated_by": "Desk",
                  "updated_at": NOW}
        merged = merge_projects(config, {"app": record})
        project = merged["app"]
        self.assertEqual(project.state, "paused")
        self.assertEqual(project.members, MEMBERS)
        again = project_to_record(project, updated_by="Desk", updated_at=NOW)
        self.assertEqual(again.get("state"), "paused")
        self.assertEqual(again.get("members"), MEMBERS)


class TestConfigOnlyProjects(unittest.TestCase):
    """Carried from the #613 QA: config-only state, not just store records."""

    def test_config_only_state_is_parsed_and_merged(self):
        for state, enabled in (("active", True), ("paused", False), ("archived", False)):
            with self.subTest(state=state):
                config = make_config(projects={"app": {"repo": "org/app", "state": state}})
                self.assertEqual(config.projects["app"].state, state)
                project = merge_projects(config, {})["app"]
                self.assertEqual(project.state, state)
                self.assertEqual(project.enabled, enabled)

    def test_a_bad_config_state_is_a_config_error(self):
        from swarmly.telegram.config import ConfigError
        with self.assertRaises(ConfigError):
            make_config(projects={"app": {"repo": "org/app", "state": "retired"}})


class TestMembersOrder(unittest.TestCase):
    """The member order is the coordinator succession (§6.3), so it must survive."""

    def test_member_order_is_kept_through_merge_and_record(self):
        members = {"Claudebot": {"roles": ["coordinator"]},
                   "Hydrogen": {"roles": ["architect"]},
                   "Codex": {"roles": ["developer"]}}
        config = store_config(app={"repo": "org/app", "members": members})
        self.assertEqual(list(config.projects["app"].members), list(members))
        record = project_to_record(config.projects["app"], updated_by="Desk",
                                   updated_at=NOW)
        merged = merge_projects(config, {"app": record})["app"]
        self.assertEqual(list(merged.members), list(members))
        again = project_to_record(merged, updated_by="Desk", updated_at=NOW)
        self.assertEqual(list(again["members"]), list(members))


class TestStateWinsOverEnabled(unittest.TestCase):
    def test_state_wins_over_a_disagreeing_enabled(self):
        config = store_config(app={"repo": "org/app"})
        paused = merge_projects(config, {"app": {"repo": "org/app", "enabled": True,
                                                 "state": "paused"}})["app"]
        self.assertFalse(paused.enabled)               # paused does not route
        self.assertEqual(paused.state, "paused")
        active = merge_projects(config, {"app": {"repo": "org/app", "enabled": False,
                                                 "state": "active"}})["app"]
        self.assertTrue(active.enabled)                # active routes even if enabled is false
        self.assertEqual(active.state, "active")
        archived = merge_projects(config, {"app": {"repo": "org/app", "enabled": True,
                                                   "state": "archived"}})["app"]
        self.assertFalse(archived.enabled)
        self.assertEqual(archived.state, "archived")

    def test_an_old_record_without_state_still_reads(self):
        config = store_config(app={"repo": "org/app"})
        for record, state, enabled in (
                ({"repo": "org/app", "enabled": True}, "active", True),
                ({"repo": "org/app", "enabled": False}, "paused", False),
                ({"repo": "org/app"}, "active", True)):
            with self.subTest(record=record):
                project = merge_projects(config, {"app": record})["app"]
                self.assertEqual(project.state, state)
                self.assertEqual(project.enabled, enabled)

    def test_a_config_only_project_still_reads_as_before(self):
        config = store_config(app={"repo": "org/app", "enabled": False})
        project = merge_projects(config, {})["app"]
        self.assertEqual(project.state, "paused")
        self.assertFalse(project.enabled)


class TestTheCommandsWriteState(unittest.TestCase):
    def test_add_disable_enable_move_state_and_enabled_together(self):
        with tempfile.TemporaryDirectory() as d1, tempfile.TemporaryDirectory() as ws1:
            clock = StoreClock()
            channel = _make_store_channel(tmp_dir=Path(d1), group=FakeGroup(clock),
                                          workspace={"root": ws1})
            channel.is_coordinator = lambda **_kw: True

            async def go():
                await channel.state_link.store.start()
                await channel.state_link.store.claim_lease(10 ** 6)
                await channel.handle_event(event(
                    "/project new app org/app", author_id=ADMIN_ID,
                    username="admin", is_bot=False, thread_id=50, message_id=1))
                record = channel.state_link.store.read(K.project("app"))
                self.assertEqual(record.get("state"), "active")
                self.assertTrue(record.get("enabled"))

                await channel.handle_event(event(
                    "/project disable app", author_id=ADMIN_ID, username="admin",
                    is_bot=False, thread_id=50, message_id=2))
                record = channel.state_link.store.read(K.project("app"))
                self.assertEqual(record.get("state"), "paused")
                self.assertFalse(record.get("enabled"))

                await channel.handle_event(event(
                    "/project enable app", author_id=ADMIN_ID, username="admin",
                    is_bot=False, thread_id=50, message_id=3))
                record = channel.state_link.store.read(K.project("app"))
                self.assertEqual(record.get("state"), "active")
                self.assertTrue(record.get("enabled"))

            run(go())

    def test_disable_keeps_members_and_the_repo(self):
        with tempfile.TemporaryDirectory() as d1, tempfile.TemporaryDirectory() as ws1:
            clock = StoreClock()
            channel = _make_store_channel(tmp_dir=Path(d1), group=FakeGroup(clock),
                                          workspace={"root": ws1})
            channel.is_coordinator = lambda **_kw: True

            async def go():
                await channel.state_link.store.start()
                await channel.state_link.store.claim_lease(10 ** 6)
                await channel.handle_event(event(
                    "/project new app org/app", author_id=ADMIN_ID,
                    username="admin", is_bot=False, thread_id=50, message_id=1))
                record = channel.state_link.store.read(K.project("app"))
                record = dict(record, members={"Codex": {"roles": ["developer"]}})
                await channel.state_link.store.write(K.project("app"), record)
                await channel.handle_event(event(
                    "/project disable app", author_id=ADMIN_ID, username="admin",
                    is_bot=False, thread_id=50, message_id=2))
                after = channel.state_link.store.read(K.project("app"))
                self.assertEqual(after.get("members"), {"Codex": {"roles": ["developer"]}})
                self.assertEqual(after.get("repo"), "org/app")

            run(go())


if __name__ == "__main__":
    unittest.main()
