"""Acceptance tests for #981 (slice 3 of #978): topic coordinators.

A topic routes to its own roster's coordinator (chosen at ``/topic new`` or inherited from
the project, and changeable with ``/role @bot coordinator``), even when that bot is not the
project's or swarm's lease holder. A down coordinator gets exactly one recorded stand-in
written by the swarm lease holder; the assigned coordinator takes the role back on return.
Each topic keeps its own session, also when one bot runs home and another topic.
"""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path

from swarmly.state import keys as K
from swarmly.telegram.presence import Presence, Pulse
from swarmly.telegram.projects import ProjectSettings, ProjectRouter
from tests.aio import run
from tests.test_state_store import Clock as StoreClock, FakeGroup
from tests.test_swarm_projects import _make_store_channel
from tests.test_telegram_channel import ADMIN_ID, GROUP, event, make_channel, make_config
from tests.test_topic_open import TopicBot, drain

PROJECT = "app"
TOPIC = 81
TOPIC_B = 82
REPO = "org/app"
PEERS = {"Codex": "CodexBot", "Hermes": "HermesBot", "Claudebot": "Claude_obot"}
MEMBERS = {
    "Claudebot": {"roles": ["coordinator"]},
    "Hermes": {"roles": ["reviewer"]},
    "Codex": {"roles": ["developer"]},
}


async def _same(incoming):
    return incoming


def admin(text, *, thread_id=TOPIC, message_id=1):
    return event(text, author_id=ADMIN_ID, username="admin", is_bot=False,
                 thread_id=thread_id, message_id=message_id)


class Slice3Case(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._ws = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.addCleanup(self._ws.cleanup)
        self.clock = StoreClock()
        self.group = FakeGroup(self.clock)
        self.channels = []

    def channel(self, alias, *, role="reviewer", peers=None, members=None,
                topics=(TOPIC,), worktrees=False):
        config_members = dict(MEMBERS if members is None else members)
        channel = _make_store_channel(
            tmp_dir=Path(self._tmp.name), alias=alias, bot_name=f"{alias}Bot",
            role=role, group=self.group, peers=dict(PEERS if peers is None else peers),
            projects={PROJECT: {"repo": REPO, "topics": list(topics),
                               "members": config_members,
                               "worktrees": worktrees}},
            workspace={"root": self._ws.name}, fake_add_clone=True,
        )
        channel._lease_clock = self.clock
        channel.presence_clock = self.clock
        channel._presence = Presence(self.clock(), down_after=60.0, grace=0.0)
        channel.is_coordinator = lambda *a, **k: True
        channel.project_auto_pause_reason = lambda key, now=None: ""
        channel._clock = lambda: self.clock()
        channel.bot = TopicBot()
        channel._test_sender.sent.clear()
        self.channels.append(channel)
        return channel

    def presence(self, channel, *, up=(), down=()):
        now = self.clock()
        for who in up:
            channel._presence.note(Pulse(alias=who, at=now))
        for who in down:
            channel._presence.note(Pulse(alias=who, at=now - 120.0))

    def start(self, *channels):
        async def go():
            for channel in channels:
                await channel.state_link.store.start()
        run(go())

    async def claim_swarm(self, channel, alias=None):
        await channel.state_link.store.claim_lease(10 ** 6)

    def project_record(self, channel):
        return channel.state_link.store.read(K.project(PROJECT)) or {}

    def topic_roster(self, channel, thread=TOPIC):
        mapping = (self.project_record(channel) or {}).get("topic_members") or {}
        return mapping.get(str(thread))

class TestTopicNewCoordinator(Slice3Case):
    def test_topic_new_assigns_chosen_coordinator_and_inherits_without_choice(self):
        hermes = self.channel("Hermes")
        self.start(hermes)
        self.presence(hermes, up=("Hermes", "Claudebot", "Codex"))

        async def go():
            await self.claim_swarm(hermes)
            reply, outcome = await hermes._topic_new_open(
                f"Work {PROJECT} coordinator Hermes", admin("", thread_id=None),
                announce=False, run_task=False)
            self.assertIn("Opened topic", reply, reply)
            chosen_tid = int(outcome["thread_id"])
            roster = self.topic_roster(hermes, chosen_tid)
            self.assertEqual(roster["Hermes"], {"roles": ["coordinator"]})
            self.assertEqual(roster["Claudebot"], {"roles": ["developer"]})
            self.assertEqual(hermes.routing_coordinator(GROUP, chosen_tid), "Hermes")

            reply2, outcome2 = await hermes._topic_new_open(
                f"Other {PROJECT}", admin("", thread_id=None),
                announce=False, run_task=False)
            self.assertIn("Opened topic", reply2, reply2)
            inherited_tid = int(outcome2["thread_id"])
            roster2 = self.topic_roster(hermes, inherited_tid)
            self.assertEqual(roster2["Claudebot"], {"roles": ["coordinator"]})
            self.assertEqual(roster2["Hermes"], {"roles": ["reviewer"]})
            self.assertEqual(hermes.routing_coordinator(GROUP, inherited_tid), "Claudebot")

        run(go())

    def test_topic_new_refuses_unknown_or_non_member_coordinator(self):
        hermes = self.channel("Hermes")
        self.start(hermes)
        async def go():
            await self.claim_swarm(hermes)
            reply, outcome = await hermes._topic_new_open(
                f"Work {PROJECT} coordinator Nobody", admin("", thread_id=None),
                announce=False, run_task=False)
            self.assertFalse(outcome.get("opened"))
            self.assertIn("not an agent", reply)
            self.assertEqual(hermes.bot.created, [])
        run(go())

    def test_approve_opened_topic_inherits_project_coordinator(self):
        from tests.test_approve_opens_topic_980 import _enable, _post_card
        from tests.test_issue_approval_cards_971 import make_env
        from tests.test_topic_cards import callback, flatten

        async def go():
            with tempfile.TemporaryDirectory() as tmp:
                members = {"Hermes": {"roles": ["coordinator"]},
                           "Claudebot": {"roles": ["reviewer"]}}
                channel, _watcher, _client, _adapter, _group = await make_env(
                    tmp, members=members)
                project = _enable(channel)
                channel._project_member_up = lambda alias, now=None: True
                await _post_card(channel, project, 600, "Fix login")
                cb, _ = callback(flatten(channel.bot.sent[-1]["reply_markup"])[0][1])
                await channel._on_aiogram_callback(cb)
                await asyncio.sleep(0)
                created = channel.bot.created
                self.assertEqual(len(created), 1, created)
                # Find the new topic id from the work link.
                tid = None
                for key in channel.state_link.store.keys("topic/"):
                    place = K.topic_of(key)
                    if place is None or place[1] is not None:
                        continue
                    data = channel.state_link.store.read(key) or {}
                    for link in data.get("links") or []:
                        if link.get("role") == "work" and str(link.get("ref") or "").endswith(
                                "/issues/600"):
                            tid = place[0]
                self.assertIsNotNone(tid, "no work topic was created")
                record = channel.state_link.store.read(K.project("app")) or {}
                roster = (record.get("topic_members") or {}).get(str(tid))
                self.assertEqual(roster["Hermes"], {"roles": ["coordinator"]})
                self.assertEqual(roster["Claudebot"], {"roles": ["reviewer"]})
                project = channel._project_owning_topic(GROUP, int(tid))
                self.assertIsNotNone(project)
                self.assertEqual(
                    channel._topic_roster_coordinator(project, GROUP, int(tid)),
                    "Hermes")
                self.assertEqual(channel.routing_coordinator(GROUP, int(tid)), "Hermes")

        run(go())

    def test_role_in_topic_changes_its_coordinator_and_routing(self):
        hermes = self.channel("Hermes", members={
            "Claudebot": {"roles": ["coordinator"]},
            "Hermes": {"roles": ["reviewer"]},
            "Codex": {"roles": ["developer"]}})
        self.start(hermes)
        self.presence(hermes, up=("Claudebot", "Hermes", "Codex"))

        async def go():
            await self.claim_swarm(hermes)
            # Bind TOPIC by opening the topic in a different id then using its binding;
            # /role works in any project-bound topic, including a config-bound one.
            self.assertTrue(await hermes._handle_topic_role(
                admin("/role@HermesBot coordinator", thread_id=TOPIC)))
            self.assertEqual(self.topic_roster(hermes, TOPIC)["Hermes"],
                             {"roles": ["coordinator"]})
            self.assertEqual(self.topic_roster(hermes, TOPIC)["Claudebot"],
                             {"roles": ["developer"]})
            self.assertEqual(hermes.routing_coordinator(GROUP, TOPIC), "Hermes")

        run(go())

    def test_topic_titles_with_for_with_as_are_not_coordinator_keywords(self):
        from swarmly.telegram.topic_open import parse_topic_new_with_coordinator
        cases = [
            ("Fix for login", ("Fix for login", None, None)),
            ("Fix for login app", ("Fix for login", "app", None)),
            ("Work with auth app", ("Work with auth", "app", None)),
            ("Save as draft", ("Save as draft", None, None)),
            ("Fix for login app coordinator Hermes",
             ("Fix for login", "app", "Hermes")),
            ("Work with auth app @Hermes", ("Work with auth", "app", "Hermes")),
        ]
        for raw, expected in cases:
            self.assertEqual(
                parse_topic_new_with_coordinator(raw, ["app"], ["hermes", "claudebot"]),
                expected, raw)
        hermes = self.channel("Hermes")
        self.start(hermes)
        async def go():
            await self.claim_swarm(hermes)
            reply, outcome = await hermes._topic_new_open(
                f"Fix for login {PROJECT}", admin("", thread_id=None),
                announce=False, run_task=False)
            self.assertIn("Opened topic", reply, reply)
            self.assertIn("Fix for login", outcome["name"])
            self.assertEqual(self.topic_roster(hermes, int(outcome["thread_id"]))
                             ["Claudebot"], {"roles": ["coordinator"]})
        run(go())

    def test_topic_member_availability_resolves_canonical_alias_casing(self):
        holder = self.channel("Claudebot", role="reviewer")
        self.start(holder)
        self.presence(holder, up=("Claudebot",))
        holder._presence.note(Pulse(alias="Hermes", at=self.clock(), frozen=True))
        self.assertFalse(holder._topic_member_up("hermes"))
        self.assertFalse(holder._topic_member_up("HERMES"))
        self.assertTrue(holder._topic_member_up("claudebot"))

    def test_topic_new_orphan_can_choose_coordinator(self):
        hermes = self.channel("Hermes")
        self.start(hermes)
        async def go():
            await self.claim_swarm(hermes)
            reply, outcome = await hermes._topic_new_open(
                "Standup coordinator Hermes", admin("", thread_id=None),
                announce=False, run_task=False)
            self.assertIn("Opened topic", reply, reply)
            tid = int(outcome["thread_id"])
            self.assertIsNone(hermes.router.project_for(GROUP, tid))
            self.assertEqual(hermes.routing_coordinator(GROUP, tid), "Hermes")
            self.assertEqual(outcome.get("coordinator"), "Hermes")
            record = hermes.state_link.store.read(K.topic_coordinator(tid))
            self.assertEqual((record or {}).get("coordinator"), "Hermes")
            # A fresh channel reading the store alone still sees the chosen coordinator.
            hermes.__dict__.pop("_orphan_coordinators", None)
            self.assertEqual(hermes.routing_coordinator(GROUP, tid), "Hermes")
        run(go())

    def test_desk_topic_new_validates_coordinator_choice(self):
        from swarmly.telegram.desk.actions import DeskActions
        from tests.test_desk_web import desk_config, real_state
        with tempfile.TemporaryDirectory() as tmp:
            state = real_state(tmp)
            run(state.start())
            record = {"repo": REPO, "topics": [TOPIC], "state": "active",
                      "enabled": True,
                      "members": {"Claudebot": {"roles": ["coordinator"]},
                                  "Hermes": {"roles": ["reviewer"]}},
                      "topic_members": {}, "worktrees": True, "monitoring": True,
                      "home_coordination": False}
            run(state.link.store.write(K.project(PROJECT), record))
            run(state.link.store.refresh())
            notes = []
            async def send_note(text):
                notes.append(text)
            actions = DeskActions(desk_config(tmp), state=state, send_note=send_note)
            bad = run(actions.act({"action": "topic.new",
                                   "value": f"Standup {PROJECT} coordinator Nobody"}))
            self.assertFalse(bad.get("ok"), bad)
            self.assertIn("not an agent", bad.get("text", ""))
            good = run(actions.act({"action": "topic.new",
                                    "value": f"Standup {PROJECT} coordinator Hermes"}))
            self.assertEqual(good.get("verdict"), "confirm", good)
            sent = run(actions.act({"code": good["confirm"]}))
            self.assertTrue(sent.get("ok"), sent)
            self.assertEqual(len(notes), 1, notes)
            from urllib.parse import unquote
            self.assertIn(f"{PROJECT} coordinator Hermes", unquote(notes[0]))

    def test_dashboard_topic_new_accepts_coordinator_choice(self):
        hermes = self.channel("Hermes")
        self.start(hermes)

        async def go():
            await self.claim_swarm(hermes)
            first = await hermes.dashboard_action(
                {"action": "topic.new", "value": f"Standup {PROJECT} coordinator Hermes"})
            self.assertEqual(first.get("verdict"), "confirm", first)
            second = await hermes.dashboard_action({"code": first["confirm"]})
            self.assertTrue(second["ok"], second)
            tid = 41
            roster = self.topic_roster(hermes, tid)
            self.assertEqual(roster["Hermes"], {"roles": ["coordinator"]})
            first_bad = await hermes.dashboard_action(
                {"action": "topic.new", "value": f"Bad {PROJECT} coordinator Nobody"})
            self.assertEqual(first_bad.get("verdict"), "confirm", first_bad)
            destroyed = await hermes.dashboard_action({"code": first_bad["confirm"]})
            self.assertFalse(destroyed.get("ok"), destroyed)
            self.assertEqual(len(hermes.bot.created), 1)

        run(go())


class TestTopicRouting(Slice3Case):
    def test_messages_and_merge_wake_follow_topic_coordinator_not_lease_holder(self):
        hermes = self.channel("Hermes")
        codex = self.channel("Codex")
        self.start(hermes, codex)
        for channel in (hermes, codex):
            self.presence(channel, up=("Claudebot", "Hermes", "Codex"))
        async def go():
            await hermes.state_link.store.claim_lease(10 ** 6)
            # Make Hermes the topic's coordinator (not the project's coordinator Claudebot).
            await hermes._handle_topic_role(
                admin("/role@HermesBot coordinator", thread_id=TOPIC))
            await codex.state_link.store.refresh()
            # A live project lease on Codex must not steal the topic's routing.
            await codex.state_link.store.write(
                K.lease(PROJECT), {"holder": "Codex", "term": 1, "ttl": 600.0,
                                   "project": PROJECT}, confirm=True)
            await codex.state_link.store.refresh()
            self.assertEqual(hermes.routing_coordinator(GROUP, TOPIC), "Hermes")
            self.assertEqual(codex.routing_coordinator(GROUP, TOPIC), "Hermes")
            facts = hermes.state_link.route_facts(GROUP, TOPIC)
            self.assertIsNotNone(facts)
            self.assertEqual(facts.coordinator, "hermes")
            msg = admin("what is left on the round?", thread_id=TOPIC)
            self.assertTrue(hermes.should_respond(msg)[0])
            self.assertFalse(codex.should_respond(msg)[0])
            # The merge/approval wake in the topic targets Hermes, not Codex.
            self.assertEqual(hermes._approval_wake_target(msg), "Hermes")
            self.assertEqual(codex._approval_wake_target(msg), "Hermes")
            # A non-lease topic coordinator's registry requests are accepted; the old
            # project coordinator (now a topic developer) is not a coordinator here.
            self.assertIn("hermes",
                          hermes.state_link._topic_coordinator_aliases(GROUP, TOPIC))
            self.assertNotIn("claudebot",
                             hermes.state_link._topic_coordinator_aliases(GROUP, TOPIC))
            # The registry mirror names the topic's coordinator too.
            hermes.topics.remember(GROUP, TOPIC, "Work")
            await hermes.state_link.registry.sync(hermes.state_link.store)
            data = hermes.state_link.store.read(K.topic(TOPIC)) or {}
            coordinators = [alias for alias, b in (data.get("agents") or {}).items()
                            if isinstance(b, dict)
                            and str(b.get("role") or "").lower() == "coordinator"]
            self.assertEqual(coordinators, ["Hermes"])
        run(go())


class TestStandIn(Slice3Case):
    def test_down_coordinator_gets_one_recorded_standin_and_returns(self):
        holder = self.channel("Claudebot", role="reviewer")
        hermes = self.channel("Hermes", role="coordinator")
        self.start(holder, hermes)
        # Hermes is the assigned coordinator and is DOWN; Claudebot is up and holds the
        # swarm lease; Codex is up but a developer (cannot hold coordinator).
        for channel in (holder, hermes):
            self.presence(channel, up=("Claudebot", "Codex"), down=("Hermes",))
        hermes._frozen = True
        async def go():
            await holder.state_link.store.claim_lease(10 ** 6)
            await hermes.state_link.store.claim_lease(10 ** 6) if False else None
            await hermes.state_link.store.refresh()
            # Bind/remember a topic whose roster names Hermes coordinator.
            await holder._handle_topic_role(
                admin("/role@HermesBot coordinator", thread_id=TOPIC))
            await hermes.state_link.store.refresh()
            self.assertEqual(holder._topic_roster_coordinator(
                holder.router.project_for(GROUP, TOPIC, include_disabled=True), GROUP, TOPIC),
                "Hermes")
            # A non-holder does not write the record.
            self.assertEqual(await hermes._sync_topic_standins(), 0)
            self.assertIsNone(holder.state_link.store.read(K.topic_standin(TOPIC)))
            # The swarm lease holder's beat records exactly one stand-in.
            await holder.state_link.beat(now=self.clock())
            await hermes.state_link.store.refresh()
            record = holder.state_link.store.read(K.topic_standin(TOPIC))
            self.assertIsInstance(record, dict, record)
            self.assertEqual(record["coordinator"], "Hermes")
            self.assertEqual(record["stand_in"], "Claudebot")
            keys = [key for key in holder.state_link.store.keys("topic/")
                    if K.standin_of(key) == TOPIC]
            self.assertEqual(keys, [K.topic_standin(TOPIC)])
            self.assertEqual(holder.routing_coordinator(GROUP, TOPIC), "Claudebot")
            self.assertEqual(hermes.routing_coordinator(GROUP, TOPIC), "Claudebot")
            facts = holder.state_link.route_facts(GROUP, TOPIC)
            self.assertEqual(facts.coordinator, "claudebot")
            msg = admin("status?", thread_id=TOPIC)
            self.assertTrue(holder.should_respond(msg)[0])
            self.assertFalse(hermes.should_respond(msg)[0])
            # Another beat keeps one record, never two.
            await holder.state_link.beat(now=self.clock() + 1)
            self.assertEqual(holder.state_link.store.read(K.topic_standin(TOPIC)),
                             record)
            # The registry mirror shows the active stand-in as coordinator while down.
            holder.topics.remember(GROUP, TOPIC, "Work")
            holder.topics.touch(GROUP, TOPIC)
            await holder.state_link.registry.sync(holder.state_link.store)
            data = holder.state_link.store.read(K.topic(TOPIC)) or {}
            self.assertIn("Claudebot", data.get("agents") or {})
            self.assertEqual((data.get("agents") or {})["Claudebot"].get("role"),
                             "coordinator")
            # Hermes returns: the record is removed and routing goes back.
            for channel in (holder, hermes):
                self.presence(channel, up=("Claudebot", "Codex", "Hermes"))
            hermes._frozen = False
            self.clock.t += 2
            await holder.state_link.beat(now=self.clock())
            await hermes.state_link.store.refresh()
            self.assertIsNone(holder.state_link.store.read(K.topic_standin(TOPIC)))
            self.assertEqual(holder.routing_coordinator(GROUP, TOPIC), "Hermes")
            self.assertEqual(hermes.routing_coordinator(GROUP, TOPIC), "Hermes")
        run(go())

    def test_unassigned_standin_loses_routing_before_the_next_beat(self):
        holder = self.channel("Claudebot", role="developer",
                              members={"Hermes": {"roles": ["coordinator"]},
                                       "Codex": {"roles": ["reviewer"]},
                                       "Claudebot": {"roles": ["developer"]}})
        codex = self.channel("Codex", role="reviewer",
                             members={"Hermes": {"roles": ["coordinator"]},
                                      "Codex": {"roles": ["reviewer"]},
                                      "Claudebot": {"roles": ["developer"]}})
        self.start(holder, codex)
        for channel in (holder, codex):
            self.presence(channel, up=("Claudebot", "Codex"), down=("Hermes",))
        async def go():
            await holder.state_link.store.claim_lease(10 ** 6)
            # A copied roster: Hermes coordinator, Codex reviewer, Claudebot developer.
            self.assertTrue(await holder._handle_topic_members(
                admin("/topic assign Codex reviewer", thread_id=TOPIC)))
            await codex.state_link.store.refresh()
            await holder.state_link.beat(now=self.clock())
            record = holder.state_link.store.read(K.topic_standin(TOPIC))
            self.assertEqual((record or {}).get("stand_in"), "Codex")
            self.assertEqual(holder.routing_coordinator(GROUP, TOPIC), "Codex")
            self.assertEqual(codex.routing_coordinator(GROUP, TOPIC), "Codex")
            # Admin revokes Codex from the topic; before any beat/holder cleanup, Codex
            # must not keep routing or coordinator request authority.
            self.assertTrue(await holder._handle_topic_members(
                admin("/topic unassign Codex", thread_id=TOPIC)))
            await codex.state_link.store.refresh()
            self.assertNotIn("Codex", self.topic_roster(holder, TOPIC))
            self.assertNotEqual(holder.routing_coordinator(GROUP, TOPIC), "Codex")
            self.assertNotEqual(codex.routing_coordinator(GROUP, TOPIC), "Codex")
            self.assertNotIn("codex",
                             holder.state_link._topic_coordinator_aliases(GROUP, TOPIC))
            await holder.state_link.beat(now=self.clock() + 1)
            updated = holder.state_link.store.read(K.topic_standin(TOPIC))
            self.assertNotEqual((updated or {}).get("stand_in"), "Codex")
            self.assertNotEqual(holder.routing_coordinator(GROUP, TOPIC), "Codex")
        run(go())

    def test_assigned_coordinator_already_up_clears_a_stale_standin(self):
        holder = self.channel("Claudebot", role="coordinator")
        self.start(holder)
        self.presence(holder, up=("Claudebot", "Hermes", "Codex"))
        async def go():
            await holder.state_link.store.claim_lease(10 ** 6)
            await holder.state_link.store.write(K.topic_standin(TOPIC), {
                "topic": TOPIC, "coordinator": "Claudebot", "stand_in": "Hermes",
                "by": "previous", "at": "2026-01-01T00:00:00Z"})
            await holder.state_link.store.refresh()
            await holder.state_link.beat(now=self.clock())
            self.assertIsNone(holder.state_link.store.read(K.topic_standin(TOPIC)))
            self.assertEqual(holder.routing_coordinator(GROUP, TOPIC), "Claudebot")
        run(go())


    def test_github_transport_turn_on_non_coordinator_queues_for_coordinator_once(self):
        from tests.test_transport_enforcement import Recording
        hermes = self.channel("Hermes")
        codex = self.channel("Codex")
        claudebot = self.channel("Claudebot", role="coordinator")
        h_adapter = Recording("hermes turn")
        c_adapter = Recording("codex turn")
        hermes._adapter_for = lambda chat, thread: h_adapter
        codex._adapter_for = lambda chat, thread: c_adapter
        hermes.adapter = h_adapter
        codex.adapter = c_adapter
        for channel in (hermes, codex):
            channel._workdir_for = lambda chat, thread, create=True: Path(self._ws.name)
            channel._with_dev_env = lambda incoming, path, event=None: _same(incoming)
        self.start(hermes, codex, claudebot)
        for channel in (hermes, codex, claudebot):
            self.presence(channel, up=("Claudebot", "Hermes", "Codex"))
        async def go():
            # Codex (developer) holds the swarm lease and polls; the configured project
            # coordinator handles the admin role command, making Hermes topic coordinator.
            await codex.state_link.store.claim_lease(10 ** 6)
            await claudebot._handle_topic_role(
                admin("/role@HermesBot coordinator", thread_id=TOPIC))
            await codex.state_link.store.refresh()
            await hermes.state_link.store.refresh()
            result = await codex.run_transport_turn(
                "GitHub CI passed on #12", GROUP, TOPIC)
            await asyncio.sleep(0)
            self.assertTrue(result.ok, result)
            self.assertEqual(c_adapter.prompts, [],
                             "a non-coordinator ran a topic's GitHub event")
            # Only the topic coordinator's beat consumes and runs the queued event, once.
            await hermes.state_link.beat(now=self.clock())
            await asyncio.sleep(0)
            self.assertEqual(len(h_adapter.prompts), 1)
            self.assertIn("GitHub CI passed on #12", h_adapter.prompts[0])
            await hermes.state_link.beat(now=self.clock() + 1)
            await asyncio.sleep(0)
            self.assertEqual(len(h_adapter.prompts), 1,
                             "the queued transport event replayed")
            # The holder's next beat prunes the acknowledged event record.
            await codex.state_link.beat(now=self.clock() + 2)
            keys = [key for key in codex.state_link.store.keys("transport/")
                    if K.transport_event_of(key)]
            self.assertEqual(keys, [])
        run(go())

    def test_direct_transport_turn_still_runs_on_topic_coordinator(self):
        from tests.test_transport_enforcement import Recording
        hermes = self.channel("Hermes")
        adapter = Recording("hermes turn")
        hermes._adapter_for = lambda chat, thread: adapter
        hermes.adapter = adapter
        hermes._workdir_for = lambda chat, thread, create=True: Path(self._ws.name)
        hermes._with_dev_env = lambda incoming, path, event=None: _same(incoming)
        self.start(hermes)
        self.presence(hermes, up=("Claudebot", "Hermes", "Codex"))
        async def go():
            await hermes.state_link.store.claim_lease(10 ** 6)
            self.assertTrue(await hermes._handle_topic_role(
                admin("/role@HermesBot coordinator", thread_id=TOPIC)))
            result = await hermes.run_transport_turn(
                "GitHub CI passed on #12", GROUP, TOPIC)
            await asyncio.sleep(0)
            self.assertTrue(result.ok, result)
            self.assertEqual(len(adapter.prompts), 1)
        run(go())

    def test_legacy_project_topic_gates_transport_turn_by_project_coordinator(self):
        from tests.test_transport_enforcement import Recording
        members = {"Claudebot": {"roles": ["coordinator"]},
                   "Hermes": {"roles": ["developer"]}}
        hermes = self.channel("Hermes", members=members)
        claudebot = self.channel("Claudebot", members=members)
        h_adapter = Recording("hermes turn")
        c_adapter = Recording("claudebot turn")
        for channel, adapter in ((hermes, h_adapter), (claudebot, c_adapter)):
            channel._adapter_for = lambda chat, thread, a=adapter: a
            channel.adapter = adapter
            channel._workdir_for = lambda chat, thread, create=True: Path(self._ws.name)
            channel._with_dev_env = lambda incoming, path, event=None: _same(incoming)
        self.start(hermes, claudebot)
        for channel in (hermes, claudebot):
            self.presence(channel, up=("Claudebot", "Hermes"))
        async def go():
            await hermes.state_link.store.claim_lease(10 ** 6)
            # This config topic has no copied topic_members entry: it still routes to the
            # project's roster coordinator, so the lease-holder developer takes no turn.
            self.assertIsNone(self.topic_roster(hermes, TOPIC))
            await hermes.run_transport_turn("GitHub CI passed on #12", GROUP, TOPIC)
            await asyncio.sleep(0)
            self.assertEqual(h_adapter.prompts, [])
            await claudebot.state_link.beat(now=self.clock())
            await asyncio.sleep(0)
            self.assertEqual(len(c_adapter.prompts), 1)
            self.assertIn("GitHub CI passed on #12", c_adapter.prompts[0])
        run(go())


    def test_more_than_200_queued_events_deliver_once(self):
        holder = self.channel("Claudebot", role="reviewer")
        target = self.channel("Hermes", role="coordinator")
        self.start(holder, target)
        async def go():
            await holder.state_link.store.claim_lease(10 ** 6)
            for i in range(205):
                await holder.state_link.store.write(K.transport_event(f"e{i:04d}"), {
                    "target": "Hermes", "chat_id": GROUP, "thread_id": TOPIC,
                    "text": f"event-{i}", "project": PROJECT, "project_repo": REPO,
                    "by": "Claudebot", "at": f"{i:06d}",
                })
            calls = []

            async def record(text, chat_id, thread_id, **kw):
                calls.append(text)

            target.run_transport_turn = record
            await target.state_link.beat(now=self.clock())
            self.assertEqual(calls, [f"event-{i}" for i in range(205)])
            # Before holder cleanup the 205 live event keys all stay acked: event 0 must not
            # replay even though it is older than the last 200.
            await target.state_link.beat(now=self.clock() + 1)
            self.assertEqual(len(calls), 205)
            acks = target.state_link.store.read(K.agent("Hermes", "transport-acks")) or {}
            self.assertEqual(len(acks.get("ids") or []), 205)
            await holder.state_link.beat(now=self.clock() + 2)
            await target.state_link.beat(now=self.clock() + 3)
            self.assertEqual(len(calls), 205)
            keys = [key for key in target.state_link.store.keys("transport/")
                    if K.transport_event_of(key)]
            self.assertEqual(keys, [])
        run(go())


class TestTopicSessionIsolation(unittest.TestCase):
    def test_topics_never_share_a_session_with_home_or_each_other(self):
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as ws:
            cfg = make_config(
                adapter={"type": "echo", "cwd": tmp},
                projects={"webapp": {
                    "repo": "org/webapp", "topics": [12, 15], "worktrees": False,
                    "home_topic": 12,
                    "members": {"Hermes": {"roles": ["coordinator"]}},
                }},
            )
            channel = make_channel(cfg)
            suffixes = []

            class Dummy:
                def __init__(self, suffix):
                    self.suffix = suffix

            channel._topic_adapter = lambda workdir, suffix: suffixes.append(suffix) or Dummy(suffix)
            a_home = channel._adapter_for(GROUP, 12)
            a_other = channel._adapter_for(GROUP, 15)
            self.assertIsNot(a_home, a_other,
                             "two topics shared one adapter/session")
            self.assertIsNot(a_home, channel.adapter,
                             "a topic shared the home/General adapter")
            self.assertEqual(len(set(suffixes)), 2,
                             f"two topics shared one session state file: {suffixes}")
            self.assertEqual(len(channel._project_adapters), 2)


if __name__ == "__main__":
    unittest.main()
