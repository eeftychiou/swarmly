"""#824 / slice 4: members mean members, the per-project lock, per-topic rosters and roles.

Acceptance: empty members means nobody (one line per topic per hour, no turn); four
concurrent /project assigns all land and role checks run inside the CAS; a topic copies
the project's agents and roles at create/bind and its own list then counts; /topic assign,
/topic unassign and /role inside a topic edit only that topic; /project unassign removes
the bot from the project and every topic in one write; the Topics panel marks a role that
differs from the project.
"""

from __future__ import annotations

import asyncio
import subprocess
import tempfile
import unittest
from pathlib import Path

from swarmly.state import keys as K
from swarmly.telegram import webui
from tests.aio import run
from tests.gitenv import git_env
from tests.test_state_store import Clock as StoreClock, FakeGroup
from tests.test_swarm_projects import _make_store_channel
from tests.test_telegram_channel import ADMIN_ID, GROUP, event
from tests.test_topic_open import TopicBot, drain

PEERS = {"Codex": "CodexBot", "Hermes": "HermesBot", "Reasonix": "ReasonixBot"}
TOPIC_A = 50
TOPIC_B = 51


class TopicMembersCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._workspace = tempfile.TemporaryDirectory()
        self.clock = StoreClock()
        group = FakeGroup(self.clock)
        self.channel = _make_store_channel(
            tmp_dir=Path(self._tmp.name), alias="Claudebot", bot_name="Claude_obot",
            group=group, peers=PEERS, workspace={"root": self._workspace.name})
        self.channel.is_coordinator = lambda **_kw: True
        self.channel._clock = lambda: 1000.0
        self._seq = 0
        run(self.channel.state_link.store.start())
        run(self.channel.state_link.store.claim_lease(10 ** 6))

    def tearDown(self):
        self._tmp.cleanup()
        self._workspace.cleanup()

    def ev(self, text: str, *, thread_id=TOPIC_A, member: int = ADMIN_ID):
        self._seq += 1
        return event(text, author_id=member, username="admin", is_bot=False,
                     thread_id=thread_id, message_id=500 + self._seq)

    def project(self, command: str, *, thread_id=TOPIC_A) -> str:
        return run(self.channel._handle_project(self.ev(command, thread_id=thread_id)))

    def topic(self, command: str, *, thread_id=TOPIC_A) -> str:
        return run(self.channel._handle_topic_members(self.ev(command, thread_id=thread_id)))

    def add_project(self, key: str = "app") -> None:
        self.assertIn("created", self.project(f"/project new {key} org/{key}"))
        folder = Path(self._workspace.name) / key
        subprocess.run(["git", "init", "-q", str(folder)], check=True,
                       env=git_env())
        subprocess.run(["git", "-C", str(folder), "commit", "--allow-empty",
                        "-qm", "init"], check=True, env=git_env())

    def bind(self, key: str = "app", thread_id: int = TOPIC_A) -> str:
        return self.project(f"/project bind {key}", thread_id=thread_id)

    def record(self, key: str = "app"):
        return self.channel.state_link.store.read(K.project(key))

    def members(self, key: str = "app"):
        return (self.record(key) or {}).get("members") or {}

    def topic_members(self, key: str = "app", thread_id: int = TOPIC_A):
        mapping = (self.record(key) or {}).get("topic_members") or {}
        return mapping.get(str(thread_id))

    def make_project(self, *members: tuple[str, str], key: str = "app") -> None:
        self.add_project(key)
        for bot, roles in members:
            reply = self.project(f"/project assign {key} {bot} {roles}")
            self.assertIn("Assigned", reply, reply)


class TestEmptyMembers(TopicMembersCase):
    def test_a_project_topic_with_no_members_runs_no_turn_and_says_one_line(self):
        self.add_project()
        self.bind()
        run(self.channel.handle_event(self.ev("hello there")))
        texts = [m["text"] for m in self.channel._test_sender.sent]
        self.assertEqual(len(texts), 1, texts)
        self.assertIn("app has no agents", texts[0])
        self.assertIn("/project assign app", texts[0])
        self.assertFalse(any("received:" in t for t in texts))

    def test_empty_roster_gates_even_without_registry_facts(self):
        self.add_project()
        self.bind()
        self.assertEqual(self.channel._nonmember_topic(GROUP, TOPIC_A), "app")
        self.channel.state_link.route_facts = lambda chat, thread: None
        run(self.channel.handle_event(self.ev("hello")))
        self.assertFalse(any("received:" in m["text"]
                             for m in self.channel._test_sender.sent))
        self.assertIn("app has no agents", self.channel._test_sender.last)

    def test_the_no_agents_line_is_once_per_topic_per_hour(self):
        self.add_project()
        self.bind()
        run(self.channel.handle_event(self.ev("hello")))
        run(self.channel.handle_event(self.ev("hello again")))
        self.assertEqual(len(self.channel._test_sender.sent), 1)
        self.channel._clock = lambda: 5000.0
        run(self.channel.handle_event(self.ev("still there?")))
        self.assertEqual(len(self.channel._test_sender.sent), 2)

    def test_members_are_recognised_and_non_members_are_not(self):
        self.make_project(("Claudebot", "coordinator"))
        self.bind()
        self.assertEqual(self.channel._nonmember_topic(GROUP, TOPIC_A), "")
        original = self.channel.config.identity.alias
        try:
            self.channel.config.identity.alias = "Codex"
            self.assertEqual(self.channel._nonmember_topic(GROUP, TOPIC_A), "app")
        finally:
            self.channel.config.identity.alias = original


    def test_routing_facts_enforce_an_empty_roster(self):
        from swarmly.telegram.routing import Facts, Message, decide
        facts = Facts(me="claudebot", coordinator="claudebot",
                      linked=frozenset({"claudebot"}), members=frozenset(),
                      project="app")
        message = Message(author=None, author_is_bot=False, author_is_admin=True,
                          names_me=True, replies_to_me=False, handed_to_me=False)
        route = decide(facts, message)
        self.assertFalse(route.respond)
        self.assertEqual(route.nonmember, "app")

        self.add_project()
        self.bind()
        channel = self.channel
        old_gate = channel._nonmember_project
        channel._nonmember_project = lambda _event: ""
        channel.state_link.route_facts = lambda chat, thread: Facts(
            me="claudebot", coordinator="claudebot",
            linked=frozenset({"claudebot"}))
        try:
            run(channel.handle_event(self.ev("hello")))
        finally:
            channel._nonmember_project = old_gate
        self.assertFalse(any("received:" in m["text"]
                             for m in channel._test_sender.sent))


class TestConcurrentAssigns(TopicMembersCase):
    def test_four_concurrent_assigns_all_land(self):
        self.add_project()
        self.project("/project assign app Claudebot coordinator")
        bots = [("Codex", "developer"), ("Hermes", "reviewer"),
                ("Reasonix", "qa-tester"), ("Antigravity", "researcher")]

        async def go():
            return await asyncio.gather(*[
                self.channel._handle_project(self.ev(
                    f"/project assign app {bot} {role}"))
                for bot, role in bots])

        replies = run(go())
        for bot, role in bots:
            self.assertTrue(any("Assigned" in r and bot in r for r in replies), replies)
            self.assertEqual(self.members()[bot]["roles"], [role])

    def test_two_concurrent_coordinator_assigns_leave_exactly_one(self):
        self.add_project()

        async def go():
            return await asyncio.gather(*[
                self.channel._handle_project(self.ev(
                    f"/project assign app {bot} coordinator"))
                for bot in ("Codex", "Hermes")])

        replies = run(go())
        self.assertEqual(sum(1 for r in replies if "Assigned" in r), 1, replies)
        self.assertEqual(sum(1 for r in replies if "already holds it" in r), 1, replies)
        holders = [name for name, spec in self.members().items()
                   if "coordinator" in spec["roles"]]
        self.assertEqual(len(holders), 1, holders)

    def test_member_writes_are_serialized_per_project(self):
        self.add_project()
        self.project("/project assign app Claudebot coordinator")
        real = self.channel._project_cas_write
        state = {"active": 0, "max": 0}

        async def spy(store, pkey, build):
            state["active"] += 1
            state["max"] = max(state["max"], state["active"])
            await asyncio.sleep(0)
            try:
                return await real(store, pkey, build)
            finally:
                state["active"] -= 1

        self.channel._project_cas_write = spy
        bots = [("Codex", "developer"), ("Hermes", "reviewer"),
                ("Reasonix", "qa-tester"), ("Antigravity", "researcher")]

        async def go():
            return await asyncio.gather(*[
                self.channel._handle_project(self.ev(
                    f"/project assign app {bot} {role}"))
                for bot, role in bots])

        run(go())
        self.assertEqual(state["max"], 1)
        self.assertTrue(all(self.members()[bot]["roles"] == [role]
                            for bot, role in bots))

    def test_role_checks_run_against_the_latest_record(self):
        self.make_project(("Claudebot", "coordinator"))
        reply = self.project("/project assign app Codex coordinator")
        self.assertIn("already holds it", reply)
        self.assertNotIn("Codex", self.members())
        reply = self.project("/project assign app Claudebot coordinator,developer")
        self.assertIn("cannot be held together", reply)


class TestTopicRoster(TopicMembersCase):
    def test_bind_copies_the_project_agents_and_roles_into_the_topic(self):
        self.make_project(("Claudebot", "coordinator"), ("Codex", "developer"))
        self.bind()
        roster = self.topic_members()
        self.assertEqual(roster, {"Claudebot": {"roles": ["coordinator"]},
                                  "Codex": {"roles": ["developer"]}})

    def test_topic_creation_copies_the_project_agents_and_roles(self):
        self.make_project(("Claudebot", "coordinator"), ("Codex", "developer"))
        self.bind(thread_id=TOPIC_A)
        project = self.channel.router.project_for(GROUP, TOPIC_A)
        reply = run(self.channel._bind_new_topic_to_project(
            self.ev("new topic", thread_id=TOPIC_A), GROUP, TOPIC_B, project=project))
        self.assertEqual(reply, "app")
        self.assertEqual(self.topic_members(thread_id=TOPIC_B),
                         {"Claudebot": {"roles": ["coordinator"]},
                          "Codex": {"roles": ["developer"]}})

    def test_topic_new_copies_the_project_roster_into_the_new_topic(self):
        self.make_project(("Claudebot", "coordinator"), ("Codex", "developer"))
        bot = TopicBot()
        self.channel.bot = bot

        async def go():
            await self.channel.handle_event(self.ev("/topic new Work app"))
            await drain(self.channel)
        run(go())
        self.assertTrue(bot.created)
        # The created topic is the project's only topic other than the source binding.
        topics = [tid for cid, tid in self.channel.router.topics_of("app")
                  if tid != TOPIC_A]
        self.assertEqual(len(topics), 1, topics)
        self.assertEqual(self.topic_members(thread_id=topics[0]),
                         {"Claudebot": {"roles": ["coordinator"]},
                          "Codex": {"roles": ["developer"]}})

    def test_topic_assign_through_handle_event(self):
        self.make_project(("Claudebot", "coordinator"))
        self.bind(thread_id=TOPIC_A)
        run(self.channel.handle_event(self.ev("/topic assign Codex developer")))
        self.assertEqual(self.topic_members(thread_id=TOPIC_A)["Codex"],
                         {"roles": ["developer"]})
        self.assertEqual(self.members()["Codex"], {"roles": ["developer"]})
        self.assertTrue(any("Assigned Codex" in m["text"]
                            for m in self.channel._test_sender.sent))

    def test_topic_assign_adds_to_this_topic_and_project_only(self):
        self.make_project(("Claudebot", "coordinator"))
        self.bind(thread_id=TOPIC_A)
        self.bind(thread_id=TOPIC_B)
        reply = self.topic("/topic assign Codex developer")
        self.assertIn("Assigned Codex", reply)
        self.assertEqual(self.topic_members(thread_id=TOPIC_A)["Codex"],
                         {"roles": ["developer"]})
        self.assertEqual(self.members()["Codex"], {"roles": ["developer"]})
        self.assertNotIn("Codex", self.topic_members(thread_id=TOPIC_B))

    def test_topic_assign_existing_member_changes_only_this_topic(self):
        self.make_project(("Claudebot", "coordinator"), ("Codex", "developer"))
        self.bind(thread_id=TOPIC_A)
        self.bind(thread_id=TOPIC_B)
        reply = self.topic("/topic assign Codex reviewer")
        self.assertIn("Assigned Codex", reply)
        self.assertEqual(self.topic_members(thread_id=TOPIC_A)["Codex"],
                         {"roles": ["reviewer"]})
        self.assertEqual(self.topic_members(thread_id=TOPIC_B)["Codex"],
                         {"roles": ["developer"]})
        self.assertEqual(self.members()["Codex"], {"roles": ["developer"]})

    def test_topic_assign_refuses_forbidden_roles_inside_cas(self):
        self.make_project(("Claudebot", "coordinator"))
        self.bind()
        reply = self.topic("/topic assign Codex coordinator,developer")
        self.assertIn("cannot be held together", reply)
        self.assertNotIn("Codex", self.topic_members())
        self.assertNotIn("Codex", self.members())

    def test_topic_unassign_removes_only_from_this_topic(self):
        self.make_project(("Claudebot", "coordinator"), ("Codex", "developer"))
        self.bind(thread_id=TOPIC_A)
        self.bind(thread_id=TOPIC_B)
        reply = self.topic("/topic unassign Codex")
        self.assertIn("Unassigned Codex", reply)
        self.assertNotIn("Codex", self.topic_members(thread_id=TOPIC_A))
        self.assertEqual(self.topic_members(thread_id=TOPIC_B)["Codex"],
                         {"roles": ["developer"]})
        self.assertEqual(self.members()["Codex"], {"roles": ["developer"]})

    def test_project_unassign_removes_from_project_and_every_topic_in_one_write(self):
        self.make_project(("Claudebot", "coordinator"), ("Codex", "developer"))
        self.bind(thread_id=TOPIC_A)
        self.bind(thread_id=TOPIC_B)
        reply = self.project("/project unassign app Codex")
        self.assertIn("Unassigned Codex", reply)
        self.assertNotIn("Codex", self.members())
        self.assertNotIn("Codex", self.topic_members(thread_id=TOPIC_A))
        self.assertNotIn("Codex", self.topic_members(thread_id=TOPIC_B))

    def test_project_assign_adds_to_existing_topics_with_the_project_roster(self):
        self.make_project(("Claudebot", "coordinator"))
        self.bind()
        reply = self.project("/project assign app Codex developer")
        self.assertIn("Codex", self.topic_members())
        self.assertEqual(self.members()["Codex"], {"roles": ["developer"]})
        self.assertNotIn("/topic assign", reply)

    def test_project_assign_reaches_topics_that_match_the_project_roster(self):
        self.make_project(("Claudebot", "coordinator"))
        self.bind(thread_id=TOPIC_A)
        self.bind(thread_id=TOPIC_B)
        reply = self.project("/project assign app Codex developer")
        self.assertIn("Assigned Codex", reply)
        self.assertNotIn("/topic assign", reply)
        for topic in (TOPIC_A, TOPIC_B):
            self.assertEqual(self.topic_members(thread_id=topic),
                             {"Claudebot": {"roles": ["coordinator"]},
                              "Codex": {"roles": ["developer"]}})
        self.assertEqual(self.channel._nonmember_topic(GROUP, TOPIC_A), "")
        original = self.channel.config.identity.alias
        try:
            self.channel.config.identity.alias = "Codex"
            self.assertEqual(self.channel._nonmember_topic(GROUP, TOPIC_A), "")
        finally:
            self.channel.config.identity.alias = original

    def test_project_assign_keeps_a_custom_topic_roster_and_names_the_command(self):
        self.make_project(("Claudebot", "coordinator"), ("Hermes", "developer"))
        self.bind(thread_id=TOPIC_A)
        self.bind(thread_id=TOPIC_B)
        run(self.channel.handle_event(self.ev("/role@HermesBot reviewer", thread_id=TOPIC_A)))
        self.assertEqual(self.topic_members(thread_id=TOPIC_A)["Hermes"],
                         {"roles": ["reviewer"]})
        reply = self.project("/project assign app Codex developer")
        self.assertIn("Assigned Codex", reply)
        # B still matched the project's roster, so it got the new member.
        self.assertEqual(self.topic_members(thread_id=TOPIC_B),
                         {"Claudebot": {"roles": ["coordinator"]},
                          "Hermes": {"roles": ["developer"]},
                          "Codex": {"roles": ["developer"]}})
        # A had its own roster (Hermes's role differs): kept, and the reply says how.
        self.assertNotIn("Codex", self.topic_members(thread_id=TOPIC_A))
        self.assertEqual(self.topic_members(thread_id=TOPIC_A),
                         {"Claudebot": {"roles": ["coordinator"]},
                          "Hermes": {"roles": ["reviewer"]}})
        self.assertIn(f"topic {TOPIC_A}", reply.lower())
        self.assertIn("/topic assign Codex developer", reply)

    def test_nonmember_notice_gives_topic_assign_for_a_topic_with_its_own_roster(self):
        self.make_project(("Claudebot", "coordinator"))
        self.bind(thread_id=TOPIC_A)
        original_alias = self.channel.config.identity.alias
        original_name = self.channel.config.identity.name
        try:
            self.channel.config.identity.alias = "Codex"
            self.channel.config.identity.name = "CodexBot"
            notice = self.ev("@CodexBot what is left?", thread_id=TOPIC_A)
            run(self.channel._nonmember_notice(notice, "app"))
            line = self.channel._test_sender.last
        finally:
            self.channel.config.identity.alias = original_alias
            self.channel.config.identity.name = original_name
        self.assertIn("not assigned to project app", line)
        self.assertIn("/topic assign", line)
        self.assertNotIn("/project assign", line)

    def test_agents_not_on_the_topic_list_ignore_that_topic(self):
        self.make_project(("Claudebot", "coordinator"), ("Codex", "developer"))
        self.bind(thread_id=TOPIC_A)
        self.bind(thread_id=TOPIC_B)
        # Codex is removed from topic A only; routing in topic A must now ignore Codex.
        self.topic("/topic unassign Codex", thread_id=TOPIC_A)
        project = self.channel.router.project_for(GROUP, TOPIC_A)
        roster = self.channel._topic_members(project, GROUP, TOPIC_A)
        self.assertNotIn("Codex", roster)
        roster_b = self.channel._topic_members(
            self.channel.router.project_for(GROUP, TOPIC_B), GROUP, TOPIC_B)
        self.assertIn("Codex", roster_b)

    def test_topic_assign_is_admin_only(self):
        self.make_project(("Claudebot", "coordinator"))
        self.bind()
        reply = self.topic("/topic assign Hermes reviewer", )
        # normal admin path works; a non-admin gets the refusal
        self.assertIn("Assigned", reply)
        reply = self.topic("/topic assign Reasonix researcher", )
        self.assertIn("Assigned", reply)
        non_admin = self.topic_reply_as_member(42, "/topic assign Nobody reviewer")
        self.assertIn("only the admin", non_admin)

    def topic_reply_as_member(self, member_id: int, command: str) -> str:
        return run(self.channel._handle_topic_members(
            self.ev(command, member=member_id)))


class TestPausedAndArchivedTopics(TopicMembersCase):
    def _paused(self, state: str) -> None:
        self.make_project(
            ("Claudebot", "coordinator"), ("Codex", "developer"), ("Hermes", "developer"))
        self.bind(thread_id=TOPIC_A)
        self.bind(thread_id=TOPIC_B)
        reply = self.project(f"/project {state} app")
        self.assertIn("app", reply)
        self.assertIsNone(self.channel.router.project_for(GROUP, TOPIC_A))
        self.assertIsNotNone(self.channel.router.project_for(
            GROUP, TOPIC_A, include_disabled=True))

    def _check_role(self, state: str) -> None:
        self._paused(state)
        before_role = self.channel.config.identity.role
        before_peers = dict(self.channel.config.peer_roles)
        run(self.channel.handle_event(self.ev("/role@HermesBot reviewer")))
        self.assertEqual(self.topic_members(thread_id=TOPIC_A)["Hermes"],
                         {"roles": ["reviewer"]})
        self.assertEqual(self.topic_members(thread_id=TOPIC_B)["Hermes"],
                         {"roles": ["developer"]})
        self.assertEqual(self.members()["Hermes"], {"roles": ["developer"]})
        self.assertEqual(self.channel.config.identity.role, before_role)
        self.assertEqual(self.channel.config.peer_roles, before_peers)
        self.assertEqual(self.channel.membership.state.role, before_role)
        # The sole topic coordinator cannot be demoted, even paused/archived.
        run(self.channel.handle_event(self.ev("/role@Claude_obot developer")))
        self.assertEqual(self.topic_members(thread_id=TOPIC_A)["Claudebot"],
                         {"roles": ["coordinator"]})
        self.assertEqual(self.channel.membership.state.role, before_role)

    def _check_assign(self, state: str) -> None:
        self._paused(state)
        reply = self.topic("/topic assign Reasonix reviewer")
        self.assertIn("Assigned Reasonix", reply)
        self.assertNotIn("not bound", reply)
        self.assertEqual(self.topic_members(thread_id=TOPIC_A)["Reasonix"],
                         {"roles": ["reviewer"]})
        self.assertEqual(self.members()["Reasonix"], {"roles": ["reviewer"]})
        self.assertNotIn("Reasonix", self.topic_members(thread_id=TOPIC_B))
        reply = self.topic("/topic unassign Reasonix")
        self.assertIn("Unassigned Reasonix", reply)
        self.assertNotIn("Reasonix", self.topic_members(thread_id=TOPIC_A))
        self.assertIn("Reasonix", self.members())
        self.assertEqual(self.record()["state"],
                         "paused" if state == "pause" else "archived")

    def test_paused_role_changes_only_that_topic(self):
        self._check_role("pause")

    def test_archived_role_changes_only_that_topic(self):
        self._check_role("archive")

    def test_paused_topic_assign_unassign_resolve_the_project(self):
        self._check_assign("pause")

    def test_archived_topic_assign_unassign_resolve_the_project(self):
        self._check_assign("archive")


class TestTopicCoordinatorInvariant(TopicMembersCase):
    def test_topic_unassign_refuses_the_only_coordinator(self):
        self.make_project(("Claudebot", "coordinator"), ("Codex", "developer"))
        self.bind()
        reply = self.topic("/topic unassign Claudebot")
        self.assertIn("only coordinator", reply)
        self.assertEqual(self.topic_members()["Claudebot"],
                         {"roles": ["coordinator"]})
        self.assertEqual(self.topic_members()["Codex"], {"roles": ["developer"]})
        self.assertEqual(self.members()["Claudebot"], {"roles": ["coordinator"]})
        self.assertIn("Unassigned Codex", self.topic("/topic unassign Codex"))
        self.assertEqual(self.topic_members(), {"Claudebot": {"roles": ["coordinator"]}})

    def test_role_refuses_demoting_the_only_topic_coordinator(self):
        self.make_project(("Claudebot", "coordinator"), ("Codex", "developer"))
        self.bind()
        before = self.channel.config.identity.role
        before_peers = dict(self.channel.config.peer_roles)
        run(self.channel.handle_event(self.ev("/role@Claude_obot developer")))
        self.assertEqual(self.topic_members()["Claudebot"],
                         {"roles": ["coordinator"]})
        self.assertEqual(self.channel.config.identity.role, before)
        self.assertEqual(self.channel.config.peer_roles, before_peers)
        self.assertTrue(any("only coordinator" in m["text"]
                            for m in self.channel._test_sender.sent),
                        self.channel._test_sender.sent)

    def test_project_unassign_keeps_a_topic_coordinator(self):
        self.make_project(("Claudebot", "coordinator"), ("Hermes", "developer"))
        self.bind()
        run(self.channel.handle_event(self.ev("/role@HermesBot coordinator")))
        self.assertEqual(self.topic_members()["Claudebot"],
                         {"roles": ["developer"]})
        reply = self.project("/project unassign app Hermes")
        self.assertIn("only coordinator", reply)
        self.assertEqual(self.members()["Hermes"], {"roles": ["developer"]})
        self.assertEqual(self.topic_members()["Hermes"],
                         {"roles": ["coordinator"]})


class TestPerTopicRoles(TopicMembersCase):
    def test_role_inside_a_topic_changes_only_that_topic(self):
        self.make_project(("Claudebot", "coordinator"), ("Hermes", "developer"))
        self.bind(thread_id=TOPIC_A)
        self.bind(thread_id=TOPIC_B)
        before = self.channel.config.identity.role
        run(self.channel.handle_event(self.ev("/role@HermesBot reviewer")))
        self.assertEqual(self.topic_members(thread_id=TOPIC_A)["Hermes"],
                         {"roles": ["reviewer"]})
        self.assertEqual(self.topic_members(thread_id=TOPIC_B)["Hermes"],
                         {"roles": ["developer"]})
        self.assertEqual(self.members()["Hermes"], {"roles": ["developer"]})
        self.assertEqual(self.channel.config.identity.role, before)

    def test_topic_assign_refuses_outside_a_project_topic(self):
        self.add_project()
        reply = self.topic("/topic assign Hermes reviewer", thread_id=TOPIC_B)
        self.assertIn("not bound to a project", reply)

    def test_topic_role_and_assign_accept_short_role_forms(self):
        self.make_project(("Claudebot", "coordinator"), ("Hermes", "developer"))
        self.bind()
        run(self.channel.handle_event(self.ev("/role@HermesBot QA")))
        self.assertEqual(self.topic_members()["Hermes"], {"roles": ["qa-tester"]})
        reply = self.topic("/topic assign Codex security")
        self.assertIn("Assigned Codex", reply)
        self.assertEqual(self.topic_members()["Codex"],
                         {"roles": ["security-reviewer"]})
        run(self.channel.handle_event(self.ev("/role@Claude_obot qa-testr")))
        bad = self.channel._test_sender.last
        self.assertIn("There is no role qa-testr", bad)
        self.assertIn("did you mean qa-tester?", bad.lower())

    def test_promoting_a_topic_coordinator_changes_only_that_topic(self):
        self.make_project(("Claudebot", "coordinator"), ("Hermes", "developer"))
        self.bind(thread_id=TOPIC_A)
        self.bind(thread_id=TOPIC_B)
        run(self.channel.handle_event(self.ev("/role@HermesBot coordinator")))
        roster_a = self.topic_members(thread_id=TOPIC_A)
        self.assertEqual(roster_a["Hermes"], {"roles": ["coordinator"]})
        self.assertEqual(roster_a["Claudebot"], {"roles": ["developer"]})
        self.assertEqual(self.topic_members(thread_id=TOPIC_B)["Claudebot"],
                         {"roles": ["coordinator"]})
        self.assertEqual(self.members()["Claudebot"], {"roles": ["coordinator"]})

    def test_webui_marks_roles_that_differ_from_the_project(self):
        self.make_project(("Claudebot", "coordinator"), ("Codex", "developer"))
        self.bind()
        self.topic("/topic assign Codex reviewer")
        record = self.record()
        topics = [{"topic_id": TOPIC_A, "chat_id": GROUP, "title": "Work",
                   "status": "open", "agents": {}}]
        projects = [{"key": "app", "repo": "org/app", "state": "active", "enabled": True,
                     "members": record["members"], "topics": [(None, TOPIC_A)],
                     "topic_members": record["topic_members"]}]
        cards = webui.topic_cards(now=1000.0, topics=topics, projects=projects,
                                  home_chat_id=GROUP)
        self.assertEqual(len(cards), 1)
        by_agent = {b["agent"]: b for b in cards[0]["bindings"]}
        self.assertTrue(by_agent["Codex"]["role_differs"])
        self.assertFalse(by_agent["Claudebot"]["role_differs"])
        self.assertEqual(by_agent["Codex"]["roles"], ["reviewer"])


class TestStatusSecurityNotes(unittest.TestCase):
    def test_status_request_is_tightened_to_a_leading_status(self):
        from tests.test_telegram_channel import make_channel, make_config
        channel = make_channel(make_config())
        yes = event("@coordinator status", author_id=ADMIN_ID, username="admin",
                    is_bot=False)
        no = event("@coordinator please fix the status bar", author_id=ADMIN_ID,
                   username="admin", is_bot=False)
        self.assertTrue(channel._coordinator_status_request(yes))
        self.assertFalse(channel._coordinator_status_request(no))

    def test_status_turn_posts_in_general_but_token_barred_stays_for_others(self):
        from tests.test_general_gate import channel_for
        channel, adapter, opened = channel_for()
        self.assertEqual(channel.token_barred(GROUP, None), "General")
        run(channel.handle_event(event("@coordinator status", author_id=ADMIN_ID,
                                       username="admin", is_bot=False)))
        self.assertEqual(len(adapter.prompts), 1)
        self.assertTrue(any("on it" in m["text"]
                            for m in channel._test_sender.sent))
        # The bypass is the status turn's own General reply only: ordinary token space
        # text still cannot be posted there, and the flag set anywhere else is not a status
        # turn.
        self.assertIsNone(run(channel.send("a reply", chat_id=GROUP, thread_id=None,
                                           token=True)))
        elsewhere = event("@coordinator status", author_id=ADMIN_ID, username="admin",
                          is_bot=False, thread_id=3418)
        elsewhere.general_status_turn = True
        self.assertFalse(channel._is_status_turn(elsewhere))
        general = event("@coordinator status", author_id=ADMIN_ID, username="admin",
                        is_bot=False)
        general.general_status_turn = True
        self.assertTrue(channel._is_status_turn(general))


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
