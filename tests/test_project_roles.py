"""Project members: assign, unassign, set order, and the role table (4.4, #608).

Acceptance: admin only; exactly one coordinator; coordinator + developer refused; the
compatibility table is enforced. Member order is the coordinator succession (§5.1/§6.3), so
every write keeps it, and assignments reach the page's rows (they carry ``members``).
"""

from __future__ import annotations

import itertools
import tempfile
import unittest
from pathlib import Path

from swarmly.state import keys as K
from swarmly.telegram import webui
from tests.aio import run
from tests.test_state_store import Clock as StoreClock, FakeGroup
from tests.test_swarm_projects import MEMBER_ID, _make_store_channel
from tests.test_telegram_channel import ADMIN_ID, event

NOW = 1_800_000_000.0
KEY = "app"
ROLES = ["coordinator", "architect", "developer", "reviewer", "security-reviewer",
         "qa-tester", "researcher"]
#: §6.1: the one combination the table forbids. Everything else is allowed standing roles.
FORBIDDEN = frozenset({frozenset({"coordinator", "developer"})})


def allowed(one: str, other: str) -> bool:
    return frozenset({one, other}) not in FORBIDDEN


class TestTheRoleTable(unittest.TestCase):
    """Table-driven against §6.1: every ordered pair, so symmetry is checked too."""

    def test_the_role_set_is_the_design_set(self):
        from swarmly.telegram import role_rules
        self.assertEqual(list(role_rules.ROLES), ROLES)

    def test_every_pair_matches_the_design_table(self):
        from swarmly.telegram import role_rules
        for one, other in itertools.permutations(role_rules.ROLES, 2):
            with self.subTest(pair=(one, other)):
                self.assertEqual(role_rules.compatible(one, other), allowed(one, other))
                reason = role_rules.check_roles([one, other])
                self.assertEqual(reason is None, allowed(one, other), reason)
                if not allowed(one, other):
                    self.assertIn("coordinator", reason)
                    self.assertIn("developer", reason)

    def test_each_role_alone_and_repeated_is_allowed(self):
        from swarmly.telegram import role_rules
        for one in role_rules.ROLES:
            self.assertIsNone(role_rules.check_roles([one]))
            self.assertIsNone(role_rules.check_roles([one, one]))
            self.assertTrue(role_rules.compatible(one, one))

    def test_normalize_roles(self):
        from swarmly.telegram import role_rules
        self.assertEqual(role_rules.normalize_roles(["Developer,qa-tester"]),
                         ["developer", "qa-tester"])
        self.assertEqual(role_rules.normalize_roles(["reviewer", "REVIEWER", "qa-tester"]),
                         ["reviewer", "qa-tester"])
        with self.assertRaises(ValueError):
            role_rules.normalize_roles(["developer", "wizard"])


class ProjectCommandCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._workspace = tempfile.TemporaryDirectory()
        self.channel = _make_store_channel(
            tmp_dir=Path(self._tmp.name), alias="Claudebot", bot_name="Claude_obot",
            group=FakeGroup(StoreClock()), workspace={"root": self._workspace.name})
        self.channel.is_coordinator = lambda **_kw: True
        run(self.channel.state_link.store.start())
        run(self.channel.state_link.store.claim_lease(10 ** 6))
        self._seq = 0

    def tearDown(self):
        self._tmp.cleanup()
        self._workspace.cleanup()

    def say(self, command: str, *, member: int = ADMIN_ID, thread_id=50) -> str:
        self._seq += 1
        return run(self.channel._handle_project(event(
            command, author_id=member, username="admin", is_bot=False,
            thread_id=thread_id, message_id=self._seq)))

    def add(self, key: str = KEY) -> str:
        return self.say(f"/project new {key} org/{key}")

    def record(self, key: str = KEY):
        return self.channel.state_link.store.read(K.project(key))

    def members(self, key: str = KEY):
        return (self.record(key) or {}).get("members")


class TestAssignAndUnassign(ProjectCommandCase):
    def test_assign_writes_members_in_assignment_order(self):
        self.add()
        self.assertIn("Assigned", self.say(f"/project assign {KEY} Claudebot coordinator"))
        self.assertIn("Assigned", self.say(
            f"/project assign {KEY} @Codex developer,qa-tester"))
        self.assertEqual(self.members(), {
            "Claudebot": {"roles": ["coordinator"]},
            "Codex": {"roles": ["developer", "qa-tester"]},
        })
        self.assertEqual(list(self.members()), ["Claudebot", "Codex"])

    def test_changing_roles_keeps_the_members_position(self):
        self.add()
        self.say(f"/project assign {KEY} Claudebot coordinator")
        self.say(f"/project assign {KEY} Codex developer")
        self.say(f"/project assign {KEY} Reasonix qa-tester")
        self.assertIn("Assigned", self.say(f"/project assign {KEY} Codex reviewer"))
        self.assertEqual(list(self.members()), ["Claudebot", "Codex", "Reasonix"])
        self.assertEqual(self.members()["Codex"], {"roles": ["reviewer"]})

    def test_unassign_removes_a_non_coordinator(self):
        self.add()
        self.say(f"/project assign {KEY} Claudebot coordinator")
        self.say(f"/project assign {KEY} Codex developer")
        self.assertIn("Unassigned", self.say(f"/project unassign {KEY} Codex"))
        self.assertEqual(self.members(), {"Claudebot": {"roles": ["coordinator"]}})
        self.assertIn("Cannot unassign", self.say(f"/project unassign {KEY} Codex"))

    def test_a_non_admin_cannot_assign(self):
        self.add()
        reply = self.say(f"/project assign {KEY} Codex developer", member=MEMBER_ID)
        self.assertIn("only the admin", reply)
        self.assertEqual(self.members(), {})

    def test_assign_works_in_general_too(self):
        self.add()
        reply = self.say(f"/project assign {KEY} Claudebot coordinator", thread_id=None)
        self.assertIn("Assigned", reply)

    def test_an_unknown_role_is_refused_by_name(self):
        self.add()
        reply = self.say(f"/project assign {KEY} Codex wizard")
        self.assertIn("Unknown role 'wizard'", reply)
        self.assertIn("developer", reply)             # the reply names the real roles
        self.assertEqual(self.members(), {})

    def test_a_config_only_project_materialises_on_assign(self):
        self.channel.config.projects.clear()
        from swarmly.telegram.config import ProjectSettings
        self.channel.config.projects[KEY] = ProjectSettings(
            key=KEY, repo=f"org/{KEY}", cwd="", topics=[], worktrees=False, reply_chars=None,
            enabled=True, state="active", members={})
        self.assertIsNone(self.record())
        reply = self.say(f"/project assign {KEY} Claudebot coordinator")
        self.assertIn("Assigned", reply)
        record = self.record()
        self.assertIsNotNone(record)
        self.assertEqual(record.get("state"), "active")
        self.assertEqual(record.get("members"), {"Claudebot": {"roles": ["coordinator"]}})


class TestOneCoordinatorAndTheTable(ProjectCommandCase):
    def test_coordinator_and_developer_are_refused(self):
        self.add()
        self.say(f"/project assign {KEY} Claudebot coordinator")
        for roles in ("coordinator,developer", "developer,coordinator"):
            reply = self.say(f"/project assign {KEY} Codex {roles}")
            self.assertIn("Cannot assign", reply)
            self.assertIn("coordinator", reply)
            self.assertIn("developer", reply)
            self.assertEqual(self.members(), {"Claudebot": {"roles": ["coordinator"]}})

    def test_only_one_member_may_hold_coordinator(self):
        self.add()
        self.say(f"/project assign {KEY} Claudebot coordinator")
        reply = self.say(f"/project assign {KEY} Codex coordinator")
        self.assertIn("Cannot assign coordinator", reply)
        self.assertIn("Claudebot", reply)
        self.assertEqual(list(self.members()), ["Claudebot"])

    def test_the_coordinator_cannot_be_demoted_to_none(self):
        self.add()
        self.say(f"/project assign {KEY} Claudebot coordinator")
        reply = self.say(f"/project assign {KEY} Claudebot developer")
        self.assertIn("Cannot assign", reply)
        self.assertIn("no coordinator", reply)
        self.assertEqual(self.members(), {"Claudebot": {"roles": ["coordinator"]}})

    def test_a_hand_written_uppercase_coordinator_still_counts(self):
        self.add()
        self.say(f"/project assign {KEY} Claudebot coordinator")
        record = dict(self.record())
        record["members"] = {"Claudebot": {"roles": ["Coordinator"]}}
        run(self.channel.state_link.store.write(K.project(KEY), record))
        reply = self.say(f"/project assign {KEY} Codex coordinator")
        self.assertIn("Cannot assign coordinator", reply)
        self.assertIn("Claudebot", reply)
        self.assertEqual(list(self.members()), ["Claudebot"])

    def test_the_only_coordinator_cannot_be_unassigned(self):
        self.add()
        self.say(f"/project assign {KEY} Claudebot coordinator")
        reply = self.say(f"/project unassign {KEY} Claudebot")
        self.assertIn("Cannot unassign", reply)
        self.assertIn("only coordinator", reply)
        self.assertEqual(self.members(), {"Claudebot": {"roles": ["coordinator"]}})


class TestTheOrder(ProjectCommandCase):
    def test_order_sets_the_succession_and_keeps_roles(self):
        self.add()
        for bot, roles in (("Claudebot", "coordinator"), ("Codex", "developer"),
                           ("Reasonix", "qa-tester")):
            self.say(f"/project assign {KEY} {bot} {roles}")
        self.assertIn("Order for", self.say(
            f"/project order {KEY} Reasonix Claudebot Codex"))
        self.assertEqual(list(self.members()), ["Reasonix", "Claudebot", "Codex"])
        self.assertEqual(self.members()["Codex"], {"roles": ["developer"]})

    def test_order_must_name_every_member_once(self):
        self.add()
        self.say(f"/project assign {KEY} Claudebot coordinator")
        self.say(f"/project assign {KEY} Codex developer")
        for command in (f"/project order {KEY} Claudebot",
                        f"/project order {KEY} Claudebot Codex Nobody",
                        f"/project order {KEY} Claudebot Claudebot"):
            reply = self.say(command)
            self.assertIn("Cannot set the order", reply, command)
            self.assertEqual(list(self.members()), ["Claudebot", "Codex"], command)


class TestTheWireCarriesMembers(unittest.TestCase):
    def test_the_page_rows_carry_members(self):
        view = {"key": KEY, "repo": f"org/{KEY}", "state": "active", "enabled": True,
                "topics": [],
                "members": {"Claudebot": {"roles": ["coordinator"]},
                            "Codex": {"roles": ["developer", "qa-tester"]}}}
        public = webui._public_project(view)
        self.assertIn("members", public)
        self.assertEqual(public["members"], view["members"])
        # The page's project list and the grouped panel both map through this one filter.
        self.assertEqual(list(public["members"]), ["Claudebot", "Codex"])


if __name__ == "__main__":
    unittest.main()
