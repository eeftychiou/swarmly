"""#938: a project member named by @username is stored, read and leased under its alias.

Acceptance (#939): `/project assign <name> @<username> <role>` stores the bot's alias, not
its username; members already stored by username resolve to the right bot; the lease and the
"coordinator of this project" checks recognise the bot either way; tests cover the username
form, the name form and an already-stored username entry.
"""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from swarmly.state import keys as K
from swarmly.state.telegram_store import TelegramStore
from swarmly.telegram.presence import Presence, Pulse
from swarmly.telegram.projects import project_assigns
from tests.aio import run, shared_loop
from tests.test_state_store import Clock as StoreClock, FakeGroup, FakeIO
from tests.test_swarm_projects import _make_store_channel
from tests.test_telegram_channel import ADMIN_ID, GROUP, event

PROJECT = "ace"
TOPIC = 9400
PEERS = {"Antigravity": "agy_dd_bot", "Codex": "CodexBot"}


class MemberCommandCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._workspace = tempfile.TemporaryDirectory()
        self.addCleanup(self._workspace.cleanup)
        self.clock = StoreClock()
        group = FakeGroup(self.clock)
        self.channel = _make_store_channel(
            tmp_dir=Path(self._tmp.name), alias="Claudebot", bot_name="Claude_obot",
            group=group, peers=PEERS, workspace={"root": self._workspace.name})
        self.channel.is_coordinator = lambda **_kw: True
        self.channel._clock = lambda: 1000.0
        self.channel._lease_clock = self.clock
        self.channel._wall = self.clock
        self.channel.presence_clock = self.clock
        self.channel._presence = Presence(self.clock(), down_after=60.0, grace=0.0)
        self.channel.__dict__["_loop"] = shared_loop()
        self._seq = 0
        run(self.channel.state_link.store.start())
        run(self.channel.state_link.store.claim_lease(10 ** 6))

    def ev(self, text: str, *, thread_id=TOPIC):
        self._seq += 1
        return event(text, author_id=ADMIN_ID, username="admin", is_bot=False,
                     thread_id=thread_id, message_id=700 + self._seq)

    def say(self, command: str, *, thread_id=TOPIC) -> str:
        return run(self.channel._handle_project(self.ev(command, thread_id=thread_id)))

    def record(self, key: str = PROJECT):
        return self.channel.state_link.store.read(K.project(key))

    def members(self, key: str = PROJECT):
        return (self.record(key) or {}).get("members") or {}

    def seed(self, key: str, members, *, topics=None):
        record = dict(self.record(key) or {})
        record.update({"repo": f"org/{key}", "state": "active", "enabled": True,
                       "members": members})
        if topics is not None:
            record["topics"] = topics
        run(self.channel.state_link.store.write(K.project(key), record))

    def add(self, key: str = PROJECT) -> str:
        return self.say(f"/project new {key} org/{key}")


class TestAssignStoresTheAlias(MemberCommandCase):

    def test_assigning_self_by_its_username_stores_the_alias(self):
        self.assertIn("created", self.add())
        reply = self.say(f"/project assign {PROJECT} @Claude_obot coordinator")
        self.assertIn("Assigned", reply)
        self.assertIn("Claudebot", reply)
        self.assertEqual(self.members(), {"Claudebot": {"roles": ["coordinator"]}})
        self.assertNotIn("Claude_obot", self.members())

    def test_assigning_self_by_the_bare_username_or_the_alias_stores_the_alias(self):
        for key, written in (("bare", "Claude_obot"), ("lower", "@claude_obot"),
                             ("alias", "Claudebot")):
            self.assertIn("created", self.add(key))
            reply = self.say(f"/project assign {key} {written} coordinator")
            self.assertIn("Assigned", reply)
            self.assertEqual(self.members(key),
                             {"Claudebot": {"roles": ["coordinator"]}}, key)

    def test_assigning_a_peer_by_username_still_stores_its_alias(self):
        self.add()
        reply = self.say(f"/project assign {PROJECT} Claudebot coordinator")
        self.assertIn("Assigned", reply)
        reply = self.say(f"/project assign {PROJECT} @agy_dd_bot researcher")
        self.assertIn("Assigned", reply)
        self.assertIn("Antigravity", reply)
        self.assertEqual(self.members(), {
            "Claudebot": {"roles": ["coordinator"]},
            "Antigravity": {"roles": ["researcher"]},
        })

    def test_project_order_accepts_usernames_and_stores_aliases(self):
        self.add()
        self.say(f"/project assign {PROJECT} @Claude_obot coordinator")
        self.say(f"/project assign {PROJECT} @agy_dd_bot researcher")
        reply = self.say(f"/project order {PROJECT} @agy_dd_bot @Claude_obot")
        self.assertIn("Order for", reply)
        self.assertEqual(list(self.members()), ["Antigravity", "Claudebot"])

    def test_topic_assign_accepts_usernames_and_stores_aliases(self):
        self.add()
        self.seed(PROJECT, {}, topics=[TOPIC])
        self.channel._rebuild_router()
        reply = run(self.channel._handle_topic_members(
            self.ev(f"/topic assign @Claude_obot coordinator", thread_id=TOPIC)))
        self.assertIn("Assigned", reply)
        self.assertIn("Claudebot", reply)
        record = self.record()
        self.assertEqual(record.get("members"),
                         {"Claudebot": {"roles": ["coordinator"]}})
        self.assertEqual(record.get("topic_members"), {
            str(TOPIC): {"Claudebot": {"roles": ["coordinator"]}},
        })
        reply = run(self.channel._handle_topic_members(
            self.ev("/topic assign @agy_dd_bot researcher", thread_id=TOPIC)))
        self.assertIn("Assigned", reply)
        self.assertIn("Antigravity", reply)
        self.assertEqual(
            self.record().get("topic_members")[str(TOPIC)]["Antigravity"],
            {"roles": ["researcher"]})


    def test_the_coordinator_assigned_by_username_claims_the_project_lease(self):
        self.add()
        self.assertIn("Assigned", self.say(
            f"/project assign {PROJECT} @Claude_obot coordinator"))
        self.assertIn("Assigned", self.say(
            f"/project assign {PROJECT} @agy_dd_bot researcher"))
        self.channel._presence.note(Pulse(alias="Antigravity", at=self.clock()))
        claims = self.channel.check_project_leases(now=self.clock())
        self.assertEqual([claim.alias for claim in claims], ["Claudebot"])
        self.assertTrue(self.channel.project_lease(PROJECT).holds(
            "Claudebot", now=self.clock()))


class TestExistingUsernameEntries(MemberCommandCase):

    def test_an_existing_username_member_reads_as_its_alias(self):
        self.add()
        self.seed(PROJECT, {"Claude_obot": {"roles": ["coordinator"]}})
        project = self.channel.effective_projects()[PROJECT]
        self.assertEqual(list(project.members), ["Claudebot"])
        self.assertEqual(self.channel.project_coordinator(project), "Claudebot")
        self.assertTrue(self.channel._project_may_coordinate(project, "Claudebot"))
        self.assertTrue(project_assigns(project, "Claudebot"))
        # The checks resolve the bot either way, even on a raw record.
        raw = SimpleNamespace(members={"Claude_obot": {"roles": ["coordinator"]}})
        self.assertEqual(self.channel.project_coordinator(raw), "Claudebot")
        self.assertTrue(self.channel._project_may_coordinate(raw, "Claudebot"))
        self.assertTrue(self.channel._project_may_coordinate(raw, "Claude_obot"))
        self.assertTrue(self.channel._project_member_up("Claude_obot", now=1000.0))
        self.assertTrue(self.channel._project_member_up("Claudebot", now=1000.0))

    def test_self_username_resolves_in_any_case_with_or_without_at(self):
        from swarmly.telegram.projects import resolve_member_names
        for spelling in ("Claude_obot", "claude_obot", "@claude_obot", "@CLAUDE_OBOT",
                         "CLAUDE_OBOT"):
            with self.subTest(spelling=spelling):
                self.assertEqual(self.channel.config.bot_alias_for(spelling), "Claudebot")
                self.assertEqual(
                    list(resolve_member_names(
                        {spelling: {"roles": ["coordinator"]}}, self.channel.config)),
                    ["Claudebot"])

    def test_a_lowercase_existing_username_member_reads_as_its_alias(self):
        self.add()
        self.seed(PROJECT, {"claude_obot": {"roles": ["coordinator"]}})
        project = self.channel.effective_projects()[PROJECT]
        self.assertEqual(list(project.members), ["Claudebot"])
        self.assertEqual(self.channel.project_coordinator(project), "Claudebot")
        self.assertTrue(project_assigns(project, "Claudebot"))

    def test_merging_spellings_never_combines_coordinator_and_developer(self):
        from swarmly.telegram import role_rules
        from swarmly.telegram.projects import resolve_member_names
        for roles in (
            {"Claude_obot": {"roles": ["developer"]},
             "Claudebot": {"roles": ["coordinator"]}},
            {"Claude_obot": {"roles": ["coordinator"]},
             "Claudebot": {"roles": ["developer"]}},
            {"claude_obot": {"roles": ["developer", "qa-tester"]},
             "Claudebot": {"roles": ["coordinator"]}},
        ):
            with self.subTest(roles=roles):
                merged = resolve_member_names(roles, self.channel.config)
                self.assertEqual(list(merged), ["Claudebot"])
                got = merged["Claudebot"]["roles"]
                self.assertIsNone(role_rules.check_roles(got), got)
                self.assertIn("coordinator", [r.lower() for r in got])
                self.assertNotIn("developer", [r.lower() for r in got])

    def test_an_existing_username_topic_roster_reads_as_its_alias(self):
        self.add()
        self.seed(PROJECT, {"Claude_obot": {"roles": ["coordinator"]}},
                  topics=[TOPIC])
        record = self.record()
        run(self.channel.state_link.store.write(K.project(PROJECT), {
            **record,
            "topic_members": {str(TOPIC): {
                "Claude_obot": {"roles": ["coordinator"]}}},
        }))
        project = self.channel.effective_projects()[PROJECT]
        self.assertEqual(
            project.topic_members[(None, TOPIC)],
            {"Claudebot": {"roles": ["coordinator"]}})
        self.assertEqual(
            self.channel._topic_members(project, GROUP, TOPIC),
            {"Claudebot": {"roles": ["coordinator"]}})
        self.assertTrue(self.channel._in_members(
            self.channel._topic_members(project, GROUP, TOPIC)))
        from swarmly.telegram import project_brief
        brief = project_brief.build(self.channel, project)
        self.assertEqual([name for name, _roles in brief.members], ["Claudebot"])

    def test_assigning_the_alias_repairs_an_existing_username_record(self):
        self.add()
        self.seed(PROJECT, {"Claude_obot": {"roles": ["coordinator"]}})
        reply = self.say(f"/project assign {PROJECT} Claudebot coordinator")
        self.assertIn("Assigned", reply)
        self.assertNotIn("Cannot assign", reply)
        self.assertEqual(self.members(), {"Claudebot": {"roles": ["coordinator"]}})

    def test_order_repairs_an_existing_username_record(self):
        self.add()
        self.seed(PROJECT, {
            "Claude_obot": {"roles": ["coordinator"]},
            "Antigravity": {"roles": ["researcher"]},
        })
        reply = self.say(f"/project order {PROJECT} @Claude_obot Antigravity")
        self.assertIn("Order for", reply)
        self.assertEqual(list(self.members()), ["Claudebot", "Antigravity"])

    def test_topic_assign_repairs_an_existing_username_roster(self):
        self.add()
        self.seed(PROJECT, {
            "Claude_obot": {"roles": ["coordinator"]},
            "Antigravity": {"roles": ["researcher"]},
        }, topics=[TOPIC])
        record = self.record()
        run(self.channel.state_link.store.write(K.project(PROJECT), {
            **record,
            "topic_members": {str(TOPIC): {
                "Claude_obot": {"roles": ["coordinator"]},
                "Antigravity": {"roles": ["researcher"]},
            }},
        }))
        self.channel._rebuild_router()
        reply = run(self.channel._handle_topic_members(
            self.ev("/topic assign @Claude_obot coordinator", thread_id=TOPIC)))
        self.assertIn("Assigned", reply)
        self.assertNotIn("Cannot assign", reply)
        fixed = self.record()
        self.assertEqual(fixed["members"], {
            "Claudebot": {"roles": ["coordinator"]},
            "Antigravity": {"roles": ["researcher"]},
        })
        self.assertEqual(fixed["topic_members"][str(TOPIC)], {
            "Claudebot": {"roles": ["coordinator"]},
            "Antigravity": {"roles": ["researcher"]},
        })


class ProjectLeaseAliasTests(unittest.TestCase):
    def setUp(self):
        self.loop = asyncio.new_event_loop()
        self.addCleanup(self.loop.close)
        self.clock = StoreClock()
        self.group = FakeGroup(self.clock)
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)

    def channel(self, alias, bot_name, *, role, peers):
        from tests.test_telegram_channel import make_channel, make_config
        config = make_config(
            agent={"alias": alias, "name": bot_name, "role": role},
            peers=peers,
            state={"backend": "telegram"},
            workspace={"root": str(Path(self._tmp.name) / "ws")},
        )
        config.source_path = Path(self._tmp.name) / f"{alias}.yaml"
        channel = make_channel(config)
        store = TelegramStore(alias, FakeIO(self.group, alias), clock=self.clock)
        store.CONFIRM_SECONDS = 0.0
        self.group.stores[alias] = store
        self.loop.run_until_complete(store.start())
        channel.state_link.store = store
        channel._lease_clock = self.clock
        channel.__dict__["_loop"] = self.loop
        channel.presence_clock = self.clock
        channel._presence = Presence(self.clock(), down_after=60.0, grace=0.0)
        return channel, store

    def two_bots(self):
        claudebot, cstore = self.channel(
            "Claudebot", "Claude_obot", role="coordinator",
            peers={"Antigravity": "agy_dd_bot"})
        antigravity, _astore = self.channel(
            "Antigravity", "agy_dd_bot", role="researcher",
            peers={"Claudebot": "Claude_obot"})
        self.loop.run_until_complete(cstore.claim_lease(10 ** 6))
        claudebot._presence.note(Pulse(alias="Antigravity", at=self.clock()))
        antigravity._presence.note(Pulse(alias="Claudebot", at=self.clock()))
        return (claudebot, cstore), (antigravity, _astore)

    def test_the_coordinator_assigned_by_username_claims_the_project_lease(self):
        (claudebot, cstore), (antigravity, _astore) = self.two_bots()
        project = {
            "repo": "org/ace", "topics": [TOPIC], "state": "active", "enabled": True,
            "members": {"Claudebot": {"roles": ["coordinator"]},
                        "Antigravity": {"roles": ["researcher"]}},
        }
        self.loop.run_until_complete(cstore.write(K.project(PROJECT), project))
        claims = claudebot.check_project_leases(now=self.clock())
        self.assertEqual([claim.alias for claim in claims], ["Claudebot"])
        self.assertEqual(antigravity.check_project_leases(now=self.clock()), [])
        value = cstore.read(K.lease(PROJECT))
        self.assertEqual(value["holder"], "Claudebot")

    def test_an_existing_username_record_repairs_and_the_coordinator_claims(self):
        (claudebot, cstore), (antigravity, _astore) = self.two_bots()
        project = {
            "repo": "org/ace", "topics": [TOPIC], "state": "active", "enabled": True,
            "members": {"Claude_obot": {"roles": ["coordinator"]},
                        "Antigravity": {"roles": ["researcher"]}},
            "topic_members": {str(TOPIC): {
                "Claude_obot": {"roles": ["coordinator"]},
                "Antigravity": {"roles": ["researcher"]}}},
        }
        self.loop.run_until_complete(cstore.write(K.project(PROJECT), project))
        claims = claudebot.check_project_leases(now=self.clock())
        self.assertEqual([claim.alias for claim in claims], ["Claudebot"])
        self.assertEqual(antigravity.check_project_leases(now=self.clock()), [])
        value = cstore.read(K.lease(PROJECT))
        self.assertEqual(value["holder"], "Claudebot")
        repaired = cstore.read(K.project(PROJECT))
        self.assertEqual(list(repaired["members"]), ["Claudebot", "Antigravity"])
        self.assertNotIn("Claude_obot", repaired["members"])
        self.assertEqual(list(repaired["topic_members"][str(TOPIC)]),
                         ["Claudebot", "Antigravity"])

    def test_lowercase_username_records_resolve_and_the_repair_sets_audit_fields(self):
        (claudebot, cstore), (antigravity, _astore) = self.two_bots()
        for index, spelling in enumerate(("claude_obot", "@claude_obot")):
            pkey = f"ace{index}"
            self.loop.run_until_complete(cstore.write(K.project(pkey), {
                "repo": f"org/{pkey}", "topics": [TOPIC], "state": "active",
                "enabled": True,
                "members": {spelling: {"roles": ["coordinator"]},
                            "Antigravity": {"roles": ["researcher"]}},
                "updated_by": "OldBot", "updated_at": "2000-01-01T00:00:00Z",
            }))
        claims = claudebot.check_project_leases(now=self.clock())
        self.assertEqual(sorted(claim.alias for claim in claims),
                         ["Claudebot", "Claudebot"])
        self.assertEqual(antigravity.check_project_leases(now=self.clock()), [])
        for index in range(2):
            pkey = f"ace{index}"
            repaired = cstore.read(K.project(pkey))
            self.assertEqual(list(repaired["members"]),
                             ["Claudebot", "Antigravity"])
            self.assertEqual(repaired["updated_by"], "Claudebot")
            self.assertNotEqual(repaired["updated_at"], "2000-01-01T00:00:00Z")
            self.assertEqual(cstore.read(K.lease(pkey))["holder"], "Claudebot")

    def test_repair_keeps_a_coordinator_when_spellings_combine_developer_and_coordinator(self):
        (claudebot, cstore), (antigravity, _astore) = self.two_bots()
        project = {
            "repo": "org/ace", "topics": [TOPIC], "state": "active", "enabled": True,
            "members": {"Claude_obot": {"roles": ["developer"]},
                        "Claudebot": {"roles": ["coordinator"]},
                        "Antigravity": {"roles": ["researcher"]}},
        }
        self.loop.run_until_complete(cstore.write(K.project(PROJECT), project))
        claims = claudebot.check_project_leases(now=self.clock())
        self.assertEqual([claim.alias for claim in claims], ["Claudebot"])
        self.assertEqual(antigravity.check_project_leases(now=self.clock()), [])
        repaired = cstore.read(K.project(PROJECT))
        roles = repaired["members"]["Claudebot"]["roles"]
        self.assertNotIn("developer", [r.lower() for r in roles])
        self.assertIn("coordinator", [r.lower() for r in roles])
        self.assertEqual(list(repaired["members"]), ["Claudebot", "Antigravity"])


if __name__ == "__main__":
    unittest.main()
