"""Acceptance tests for #1067: one build record per item, and one build at a time.

Driven through the public transport paths (handle_event, the coordinator's state-link
reply/command paths and the GitHub reconcile), never through new helpers, so the suite fails
on assertions against the parent commit.
"""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from swarmly.state import keys as K
from swarmly.state.records import Assignment, Binding, Link, Topic, now_iso
from swarmly.telegram.projects import ProjectSettings, project_to_record
from swarmly.telegram.adapters import EchoAdapter
from swarmly.telegram.adapters.base import AdapterReply
from swarmly.telegram.presence import Pulse
from tests.aio import run
from tests.test_state_store import Clock as StoreClock, FakeGroup
from tests.test_swarm_projects import _make_store_channel
from tests.test_telegram_channel import ADMIN_ID, GROUP, event

REPO = "o/r"
ITEM = "o/r#1067"
REF = f"https://github.com/{REPO}/issues/1067"
PR_REF = f"https://github.com/{REPO}/pull/55"
T1, T2 = 8101, 8102
HANDLES = {"Claudebot": "Claude_obot", "Hermes": "HermesBot", "Codex": "CodexBot",
           "Antigravity": "AntigravityBot"}
ROLES = {"Claudebot": "coordinator", "Hermes": "developer", "Codex": "developer",
         "Antigravity": "qa-tester"}


class Recorder(EchoAdapter):
    def __init__(self, alias):
        super().__init__(alias)
        self.prompts = []
        self.gate = None
        self.started = asyncio.Event()
        self.cancelled = False

    async def respond(self, message):
        self.prompts.append(message.text or "")
        self.started.set()
        try:
            if self.gate is not None:
                await self.gate.wait()
        except asyncio.CancelledError:
            self.cancelled = True
            raise
        return AdapterReply(text="NO_REPLY", ok=True)


class FakeGitHub:
    def __init__(self, *, prs=(), states=None):
        self.prs = list(prs)
        self.states = dict(states or {})

    def open_prs(self, repo, limit=30):
        return list(self.prs)

    def ref_kind_state(self, repo, number):
        return self.states.get(int(number))


def topic_record(tid, title, links=()):
    stamp = now_iso()
    agents = {alias: Binding(role=ROLES[alias], runtime="echo", model="echo",
                             effort="default", linked_by="test", linked_at=stamp)
              for alias in ("Hermes", "Codex", "Antigravity")}
    return Topic(topic_id=tid, chat_id=GROUP, title=title, status="open",
                 opened_by="admin", opened_at=stamp, last_activity=stamp,
                 links=list(links), agents=agents).to_dict()


def work_link(number=1067, *, assignees=("Hermes",), phase="development"):
    stamp = now_iso()
    return Link(
        id="L1", provider="github", kind="issue",
        ref=f"https://github.com/{REPO}/issues/{number}", role="work",
        title=f"#{number}", status="open", phase=phase, phase_at=stamp,
        assignees=[Assignment(agent=a, role="developer", assigned_by="Claudebot",
                              assigned_at=stamp) for a in assignees],
        added_by="Claudebot", added_at=stamp, updated_by="Claudebot", updated_at=stamp)


async def _same(incoming, path=None, event=None):
    return incoming


async def _no_folder(*args, **kwargs):
    return None


class BuildRecordCase(unittest.TestCase):
    def make_swarm(self, tmp):
        self.clock = StoreClock()
        self.group = FakeGroup(self.clock)
        self.channels = {}
        self.adapters = {}
        for alias in ("Claudebot", "Hermes", "Codex", "Antigravity"):
            peers = {other: HANDLES[other] for other in HANDLES if other != alias}
            ch = _make_store_channel(
                tmp_dir=Path(tmp), alias=alias, bot_name=HANDLES[alias],
                role=ROLES[alias], group=self.group, peers=peers,
                workspace={"root": str(tmp)},
                extra={"adapter": {"cwd": str(Path(tmp) / "work")},
                       "limits": {"peer_down_after": 1}},
                fake_add_clone=False)
            adapter = Recorder(alias)
            ch.adapter = adapter
            ch._adapter_for = lambda chat, thread, a=adapter: a
            ch._topic_adapter = lambda workdir, suffix, a=adapter: a
            ch._workdir_for = lambda chat, thread, create=True: Path(tmp)
            ch._with_dev_env = _same
            ch.resolve_topic_folder = _no_folder
            ch.project_auto_pause_reason = lambda key, now=None: ""
            ch._wall = self.group.clock
            ch.presence_clock = self.group.clock
            ch._clock = lambda: self.clock()
            ch.topics.remember(GROUP, T1, "Build 1067")
            ch.topics.remember(GROUP, T2, "Other work")
            self.channels[alias] = ch
            self.adapters[alias] = adapter
        return self.channels

    async def _seed_project(self, store, tmp):
        members = {alias: {"roles": [ROLES[alias]]} for alias in HANDLES}
        roster = {alias: {"roles": [ROLES[alias]]} for alias in HANDLES}
        project = ProjectSettings(
            key="app", repo=REPO, cwd=str(Path(tmp) / "work"),
            topics=[(None, T1), (None, T2)], members=members)
        project.topic_members = {(None, T1): dict(roster), (None, T2): dict(roster)}
        await store.write(K.project("app"), project_to_record(
            project, updated_by="admin", updated_at="2026-12-25T00:00:00Z",
            home_chat_id=GROUP))

    def start_swarm(self, tmp, *, topics=((T1, "Build 1067", ()), (T2, "Other work", ()))):
        channels = self.make_swarm(tmp)
        coord = channels["Claudebot"]
        store = coord.state_link.store

        async def go():
            for ch in channels.values():
                await ch.state_link.store.start()
            await coord.state_link.store.claim_lease(10 ** 6)
            await self._seed_project(store, tmp)
            from swarmly.state import approvals as approvals_mod
            for number in (1067, 1068):
                await approvals_mod.record_approval(store, REPO, number, by="admin:1")
            await approvals_mod.record_approval(store, "other/repo", 1067, by="admin:1")
            for tid, title, links in topics:
                await store.write(K.topic(tid), topic_record(tid, title, links))
            for ch in channels.values():
                await ch.state_link.store.refresh()
                ch._rebuild_router()

        run(go())
        return channels, store

    async def drain(self, link):
        tasks = [t for t in getattr(link, "_tasks", ()) if not t.done()]
        if tasks:
            await asyncio.gather(*tasks)

    def handoff(self, to, text, tid, message_id=100):
        ch = self.channels[to]
        ev = event(text, author_id=303, username="Claude_obot", is_bot=True,
                   thread_id=tid, message_id=message_id)
        return run(ch.handle_event(ev))

    def sent_texts(self, alias):
        return [row["text"] for row in self.channels[alias]._test_sender.sent]

    def build_record(self, alias="Hermes"):
        store = self.channels[alias].state_link.store
        run(store.refresh())
        return store.read("build/o/r#1067")


class CoreBuildRecordTests(BuildRecordCase):
    def test_two_hand_offs_of_one_item_to_two_bots_start_one_build(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.start_swarm(tmp)
            self.handoff("Hermes", f"@HermesBot: build {ITEM}.", T1, 101)
            self.handoff("Codex", f"@CodexBot: build {ITEM}.", T2, 102)

            self.assertEqual(len(self.adapters["Hermes"].prompts), 1,
                             "the first developer did not start its build")
            self.assertEqual(len(self.adapters["Codex"].prompts), 0,
                             "a second bot started building the same item")
            record = self.build_record()
            self.assertIsNotNone(record, "no build record was written for the item")
            self.assertEqual(record.get("agent"), "Hermes")
            self.assertEqual(int(record.get("topic")), T1)
            self.assertEqual(str(record.get("repo")), REPO)
            self.assertEqual(int(record.get("number")), 1067)
            self.assertTrue(record.get("since"))
            notice = " ".join(self.sent_texts("Codex"))
            self.assertIn("Hermes", notice)
            self.assertIn(str(T1), notice)

    def test_the_same_bot_named_for_one_item_in_two_topics_starts_one_build(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.start_swarm(tmp)
            self.handoff("Hermes", f"@HermesBot: build {ITEM}.", T1, 101)
            self.handoff("Hermes", f"@HermesBot: build {ITEM} now.", T2, 102)

            self.assertEqual(len(self.adapters["Hermes"].prompts), 1,
                             "the same bot started the item in two topics")
            record = self.build_record()
            self.assertEqual(int(record.get("topic")), T1)
            notice = " ".join(self.sent_texts("Hermes"))
            self.assertIn(str(T1), notice)

    def test_build_since_uses_the_wall_clock_not_the_monotonic_turn_clock(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.start_swarm(tmp)
            hermes = self.channels["Hermes"]
            hermes._clock = lambda: 42.0
            hermes._wall = lambda: 1_800_000_000.0
            hermes.presence_clock = lambda: 1_800_000_000.0
            self.handoff("Hermes", f"@HermesBot: build {ITEM}.", T1, 101)
            record = self.build_record()
            self.assertIsNotNone(record, "no build record was written")
            self.assertEqual(record.get("since"), 1_800_000_000.0,
                             "since recorded the monotonic turn clock, not wall time")

    def test_two_starts_at_nearly_the_same_moment_end_with_one_build(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.start_swarm(tmp)
            hstore = self.channels["Hermes"].state_link.store
            cstore = self.channels["Codex"].state_link.store
            # Neither bot sees the other's claim until a moment after both wrote it, as on a
            # loaded network. The write's confirm window must let them notice and give way.
            hstore.CONFIRM_SECONDS = 0.05
            cstore.CONFIRM_SECONDS = 0.05
            hstore.io.hold_for = {"Codex"}
            cstore.io.hold_for = {"Hermes"}
            ev1 = event(f"@HermesBot: build {ITEM}.", author_id=303,
                        username="Claude_obot", is_bot=True, thread_id=T1, message_id=201)
            ev2 = event(f"@CodexBot: build {ITEM}.", author_id=303,
                        username="Claude_obot", is_bot=True, thread_id=T2, message_id=202)

            async def go():
                async def release():
                    await asyncio.sleep(0.01)
                    self.group.release()
                releaser = asyncio.ensure_future(release())
                await asyncio.gather(
                    self.channels["Hermes"].handle_event(ev1),
                    self.channels["Codex"].handle_event(ev2))
                await releaser

            run(go())
            started = (len(self.adapters["Hermes"].prompts)
                       + len(self.adapters["Codex"].prompts))
            self.assertEqual(started, 1, "two concurrent starts both ran a build")
            record = self.build_record()
            self.assertIn(record.get("agent"), ("Hermes", "Codex"))
            self.assertIn(int(record.get("topic")), (T1, T2))

    def _linked_pr(self):
        stamp = now_iso()
        return Link(id="L2", provider="github", kind="pr", ref=PR_REF, role="work",
                    title="Fix #1067", issue=REF, status="open", phase="review",
                    phase_at=stamp, added_by="Claudebot", added_at=stamp,
                    updated_by="Claudebot", updated_at=stamp)

    def test_open_pr_stops_another_bot_but_not_fixes_by_its_author(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.start_swarm(tmp, topics=((T1, "Build 1067", (self._linked_pr(),)),
                                          (T2, "Other work", ())))
            pr = {"number": 55, "url": PR_REF, "title": "Fix #1067",
                  "body": "Closes #1067", "headRefName": "hermes/1067-build",
                  "author": {"login": "efty-swarm-bot"}, "state": "OPEN"}
            gh = FakeGitHub(prs=[pr])
            for alias in ("Hermes", "Codex"):
                self.channels[alias]._gh_client = gh

            self.handoff("Codex", f"@CodexBot: build {ITEM}.", T2, 101)
            self.assertEqual(len(self.adapters["Codex"].prompts), 0,
                             "an open PR did not stop another bot's build")
            notice = " ".join(self.sent_texts("Codex"))
            self.assertIn("Hermes", notice)
            self.assertIn("55", notice)

            self.handoff("Hermes", f"@HermesBot: fix {ITEM} on the PR.", T1, 102)
            self.assertEqual(len(self.adapters["Hermes"].prompts), 1,
                             "a linked PR stopped its own author from fixing it")
            record = self.build_record()
            self.assertIsNotNone(record, "no build record for the PR author")
            self.assertEqual(record.get("agent"), "Hermes")

    def test_same_topic_start_still_checks_an_open_pr_by_another_bot(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.start_swarm(tmp)
            self.handoff("Hermes", f"@HermesBot: build {ITEM}.", T1, 101)
            self.adapters["Hermes"].gate = None
            pr = {"number": 55, "url": PR_REF, "title": "Fix #1067",
                  "body": "Closes #1067", "headRefName": "codex/1067-fix",
                  "author": {"login": "efty-swarm-bot"}, "state": "OPEN"}
            self.channels["Hermes"]._gh_client = FakeGitHub(prs=[pr])
            self.handoff("Hermes", f"@HermesBot: build {ITEM} again.", T1, 102)
            self.assertEqual(len(self.adapters["Hermes"].prompts), 1,
                             "the same-topic path skipped the open-PR check")
            notice = " ".join(self.sent_texts("Hermes"))
            self.assertIn("55", notice)

    def test_a_frozen_bot_record_can_be_taken_over(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.start_swarm(tmp)
            self.handoff("Hermes", f"@HermesBot: build {ITEM}.", T1, 101)
            self.channels["Codex"]._peers_frozen["Hermes"] = {
                "ref": "quota", "until": None}
            self.handoff("Codex", f"@CodexBot: build {ITEM}.", T2, 102)
            self.assertEqual(len(self.adapters["Codex"].prompts), 1,
                             "a frozen bot's record blocked the takeover")
            record = self.build_record("Codex")
            self.assertIsNotNone(record, "no build record after the frozen takeover")
            self.assertEqual(record.get("agent"), "Codex")
            self.assertEqual(int(record.get("topic")), T2)

    def test_an_offline_bot_record_can_be_taken_over(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.start_swarm(tmp)
            self.handoff("Hermes", f"@HermesBot: build {ITEM}.", T1, 101)
            codex = self.channels["Codex"]
            table = codex.presence()
            table.grace_until = 0
            now = codex.presence_clock()
            table.note(Pulse(alias="Hermes", at=now - 1000), seen_at=now - 1000)
            self.handoff("Codex", f"@CodexBot: build {ITEM}.", T2, 102)
            self.assertEqual(len(self.adapters["Codex"].prompts), 1,
                             "an offline bot's record blocked the takeover")
            record = self.build_record("Codex")
            self.assertIsNotNone(record, "no build record for the new developer")
            self.assertEqual(record.get("agent"), "Codex")

    def test_other_roles_and_other_items_are_not_blocked(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.start_swarm(tmp)
            self.handoff("Hermes", f"@HermesBot: build {ITEM}.", T1, 101)
            # A reviewer/QA assignment on the same item is not a second build.
            self.handoff("Codex", f"ASSIGN: @Codex {ITEM} as reviewer", T2, 102)
            self.assertEqual(len(self.adapters["Codex"].prompts), 1)
            self.handoff("Antigravity", f"@AntigravityBot: QA {ITEM} please.", T2, 103)
            self.assertEqual(len(self.adapters["Antigravity"].prompts), 1)
            # Even a developer bot asked to review the item is not a second build.
            self.handoff("Codex", f"@CodexBot: please review {ITEM}.", T2, 104)
            self.assertEqual(len(self.adapters["Codex"].prompts), 2)
            record = self.build_record()
            self.assertIsNotNone(record, "no build record for the first developer")
            self.assertEqual(record.get("agent"), "Hermes")
            # A different item of the same tracking issue may be built by another developer.
            self.handoff("Codex", f"@CodexBot: build o/r#1068.", T2, 105)
            self.assertEqual(len(self.adapters["Codex"].prompts), 3)
            self.assertEqual(len(self.adapters["Antigravity"].prompts), 1)
            # The same number in another repository is a different item.
            self.handoff("Codex", "@CodexBot: build other/repo#1067.", T1, 106)
            self.assertEqual(len(self.adapters["Codex"].prompts), 4)
            other = self.channels["Codex"].state_link.store.read("build/other/repo#1067")
            self.assertIsNotNone(other)
            self.assertEqual(other.get("agent"), "Codex")


class ReassignmentAndEndTests(BuildRecordCase):
    def test_after_a_reassignment_only_the_new_developer_builds(self):
        with tempfile.TemporaryDirectory() as tmp:
            channels, store = self.start_swarm(
                tmp, topics=((T1, "Build 1067", (work_link(),)),))
            self.handoff("Hermes", f"@HermesBot: build {ITEM}.", T1, 101)
            self.assertEqual(len(self.adapters["Hermes"].prompts), 1)

            # Admin unlinks Hermes (the hand-back of its assignment); the record ends and
            # Hermes is told to stop.
            coord = channels["Claudebot"]
            reply = run(coord.state_link.registry_command(
                event("/unlink @Hermes", author_id=ADMIN_ID, username="admin",
                      is_bot=False, thread_id=T1, message_id=102)))
            self.assertIn("Hermes", reply)
            run(self.drain(coord.state_link))
            for ch in channels.values():
                run(ch.state_link.store.refresh())
            self.assertIsNone(self.build_record(),
                              "unlinking the developer left its build record open")
            self.assertTrue(any("Hermes" in text and "1067" in text
                                for text in self.sent_texts("Claudebot")),
                            "the old developer was not told to stop")

            # Coordinator assigns the item to Codex; only Codex starts a build now.
            async def assign():
                coord.state_link.note_reply(
                    GROUP, T1, "LINK: #1067 as work\nASSIGN: @Codex #1067 as developer")
                await self.drain(coord.state_link)
            run(assign())
            for ch in channels.values():
                run(ch.state_link.store.refresh())
            self.handoff("Hermes", f"@HermesBot: build {ITEM}.", T1, 103)
            self.assertEqual(len(self.adapters["Hermes"].prompts), 1,
                             "the unlinked developer started another build")
            self.handoff("Codex", f"@CodexBot: build {ITEM}.", T1, 104)
            self.assertEqual(len(self.adapters["Codex"].prompts), 1,
                             "the new developer did not start the build")
            record = self.build_record("Codex")
            self.assertIsNotNone(record, "no new build record for the new developer")
            self.assertEqual(record.get("agent"), "Codex")

    def test_an_accepted_assign_moves_the_build_record_and_tells_the_old_dev(self):
        with tempfile.TemporaryDirectory() as tmp:
            channels, store = self.start_swarm(
                tmp, topics=((T1, "Build 1067", (work_link(assignees=()),)),))
            coord = channels["Claudebot"]
            self.handoff("Hermes", f"@HermesBot: build {ITEM}.", T1, 101)
            self.assertEqual(len(self.adapters["Hermes"].prompts), 1)

            async def assign():
                coord.state_link.note_reply(
                    GROUP, T1, "ASSIGN: @Codex #1067 as developer")
                await self.drain(coord.state_link)
            run(assign())
            for ch in channels.values():
                run(ch.state_link.store.refresh())
            record = self.build_record("Codex")
            self.assertIsNotNone(record, "the assign did not move the build record")
            self.assertEqual(record.get("agent"), "Codex")
            self.assertTrue(any("Hermes" in text and "stop building" in text
                                for text in self.sent_texts("Claudebot")),
                            "the old developer was not told to stop")
            self.handoff("Hermes", f"@HermesBot: build {ITEM}.", T1, 102)
            self.assertEqual(len(self.adapters["Hermes"].prompts), 1)
            self.handoff("Codex", f"@CodexBot: build {ITEM}.", T1, 103)
            self.assertEqual(len(self.adapters["Codex"].prompts), 1)

    def test_an_assign_by_handle_stores_the_alias(self):
        with tempfile.TemporaryDirectory() as tmp:
            channels, store = self.start_swarm(
                tmp, topics=((T1, "Build 1067", (work_link(assignees=()),)),))
            coord = channels["Claudebot"]
            self.handoff("Hermes", f"@HermesBot: build {ITEM}.", T1, 101)

            async def assign():
                coord.state_link.note_reply(
                    GROUP, T1, "ASSIGN: @CodexBot #1067 as developer")
                await self.drain(coord.state_link)
            run(assign())
            for ch in channels.values():
                run(ch.state_link.store.refresh())
            record = self.build_record()
            self.assertIsNotNone(record, "the handle assign did not move the record")
            self.assertEqual(record.get("agent"), "Codex",
                             "the handle was stored instead of the bot's alias")

    def test_a_handed_back_phase_ends_the_build_record(self):
        with tempfile.TemporaryDirectory() as tmp:
            channels, store = self.start_swarm(
                tmp, topics=((T1, "Build 1067", (work_link(),)),))
            coord = channels["Claudebot"]
            self.handoff("Hermes", f"@HermesBot: build {ITEM}.", T1, 101)
            self.assertIsNotNone(self.build_record())

            async def blocked():
                coord.state_link.note_reply(
                    GROUP, T1, "PHASE: #1067 blocked — handed back")
                await self.drain(coord.state_link)
            run(blocked())
            for ch in channels.values():
                run(ch.state_link.store.refresh())
            self.assertIsNone(self.build_record(),
                              "blocking the item left its build record open")
            self.assertTrue(any("Hermes" in text and "stop building" in text
                                for text in self.sent_texts("Claudebot")))

    def test_a_reassignment_stops_the_running_old_turn(self):
        with tempfile.TemporaryDirectory() as tmp:
            channels, store = self.start_swarm(
                tmp, topics=((T1, "Build 1067", (work_link(),)),))
            hermes = self.adapters["Hermes"]
            hermes.gate = asyncio.Event()
            ev = event(f"@HermesBot: build {ITEM}.", author_id=303,
                       username="Claude_obot", is_bot=True, thread_id=T1, message_id=101)

            async def go():
                running = asyncio.ensure_future(channels["Hermes"].handle_event(ev))
                await hermes.started.wait()
                # Reassign the item in the registry and let Codex start it.
                coord = channels["Claudebot"]
                await coord.state_link.registry_command(event(
                    "/unlink @Hermes", author_id=ADMIN_ID, username="admin",
                    is_bot=False, thread_id=T1, message_id=102))
                await self.drain(coord.state_link)
                await channels["Hermes"].state_link.store.refresh()
                await channels["Codex"].state_link.store.refresh()
                coord.state_link.note_reply(
                    GROUP, T1, "LINK: #1067 as work\nASSIGN: @Codex #1067 as developer")
                await self.drain(coord.state_link)
                await channels["Codex"].handle_event(event(
                    f"@CodexBot: build {ITEM}.", author_id=303, username="Claude_obot",
                    is_bot=True, thread_id=T1, message_id=103))
                # The old bot's transport hears the record change (a state line or notice)
                # and stops its running turn.
                await channels["Hermes"].handle_event(event(
                    "#1067 was reassigned to Codex: stop building it.", author_id=303,
                    username="Claude_obot", is_bot=True, thread_id=T1, message_id=104))
                await asyncio.sleep(0)
                self.assertTrue(hermes.cancelled,
                                "the old developer's running turn was not stopped")
                try:
                    await running
                except asyncio.CancelledError:
                    pass

            run(go())
            self.assertEqual(len(self.adapters["Codex"].prompts), 1)
            record = self.build_record("Codex")
            self.assertIsNotNone(record, "no new build record for the new developer")
            self.assertEqual(record.get("agent"), "Codex")

    def test_record_ends_when_the_item_closes_or_the_pr_merges(self):
        from swarmly.github.client import GitHubClient
        with tempfile.TemporaryDirectory() as tmp:
            pr = Link(id="L2", provider="github", kind="pr", ref=PR_REF, role="work",
                      title="Fix #1067", issue=REF, status="open", phase="review",
                      phase_at=now_iso(), added_by="Claudebot", added_at=now_iso(),
                      updated_by="Claudebot", updated_at=now_iso())
            channels, store = self.start_swarm(
                tmp, topics=((T1, "Build 1067", (work_link(),)),))
            coord = channels["Claudebot"]
            self.handoff("Hermes", f"@HermesBot: build {ITEM}.", T1, 101)
            self.assertIsNotNone(self.build_record())
            # The PR opens while Hermes is building: link it as the monitor does.
            run(coord.state_link.store.refresh())
            run(coord.state_link.store.write(
                K.topic(T1), topic_record(T1, "Build 1067", (work_link(), pr))))
            for ch in channels.values():
                run(ch.state_link.store.refresh())

            def merged(self, repo, number):
                return {1067: ("open", False), 55: ("merged", True)}.get(int(number))

            with mock.patch.object(GitHubClient, "ref_kind_state", merged):
                run(coord.state_link.reconcile_github(coord.state_link.store))
            for ch in channels.values():
                run(ch.state_link.store.refresh())
            self.assertIsNone(self.build_record(),
                              "merging the PR left the build record open")

            # A fresh build is allowed now, and a closed item also ends the record.
            self.handoff("Hermes", f"@HermesBot: build {ITEM}.", T1, 102)
            self.assertIsNotNone(self.build_record(), "the fresh build was not recorded")

            def closed(self, repo, number):
                return {1067: ("closed", False), 55: ("merged", True)}.get(int(number))

            with mock.patch.object(GitHubClient, "ref_kind_state", closed):
                run(coord.state_link.reconcile_github(coord.state_link.store))
            for ch in channels.values():
                run(ch.state_link.store.refresh())
            self.assertIsNone(self.build_record(),
                              "closing the item left the build record open")

    def test_registry_shows_the_build_record_without_a_link(self):
        with tempfile.TemporaryDirectory() as tmp:
            channels, store = self.start_swarm(tmp)
            self.handoff("Hermes", f"@HermesBot: build {ITEM}.", T1, 101)
            coord = channels["Claudebot"]
            run(coord.state_link.store.refresh())
            note = coord.state_link.registry_note(GROUP, T1)
            self.assertIn("1067", note)
            self.assertIn("Hermes", note)
            listing = coord.state_link.registry.describe(coord.state_link.store)
            self.assertIn("1067", listing)
            self.assertIn("Hermes", listing)


if __name__ == "__main__":
    unittest.main()
