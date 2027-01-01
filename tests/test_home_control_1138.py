"""Acceptance tests for #1138: the home coordinator's full control over work topics.

The home coordinator can assign, unassign, block/stop, link, unlink and relink work across
any open work topic of its own project, with ``in <topic id>`` on registry lines; home
itself still holds no work, and another topic's coordinator cannot target a different topic.
"""

from __future__ import annotations

import unittest
from pathlib import Path

from swarmly.state import keys as K
from swarmly.state.links import parse_lines, parse_lines_with_refusals
from swarmly.state.records import Assignment, Link, Topic
from swarmly.telegram.projects import ProjectSettings, project_to_record
from tests.aio import run
from tests.test_home_coordinator_983 import HomeCase
from tests.test_telegram_channel import GROUP

REPO = "org/app"
HOME = 80
T1 = 81
T2 = 82
STAMP = "2026-12-25T00:00:00Z"


def issue(number: int) -> str:
    return f"https://github.com/{REPO}/issues/{number}"


def assignment(agent: str, role: str = "developer") -> Assignment:
    return Assignment(agent=agent, role=role, assigned_by="admin:1", assigned_at=STAMP)


def work(number: int, link_id: str = "L1", *, phase: str = "development",
         assignees=(), title: str = "") -> Link:
    return Link(
        id=link_id, provider="github", kind="issue", ref=issue(number), role="work",
        title=title or f"#{number} Fix", status="open", phase=phase, phase_at=STAMP,
        assignees=list(assignees), added_by="admin:1", added_at=STAMP,
        updated_by="admin:1", updated_at=STAMP,
    )


def tracking(number: int, link_id: str = "L1", *, reviewers=(), title: str = "") -> Link:
    return Link(
        id=link_id, provider="github", kind="issue", ref=issue(number), role="tracking",
        title=title or f"#{number} Tracking", reviewers=list(reviewers),
        added_by="admin:1", added_at=STAMP, updated_by="admin:1", updated_at=STAMP,
    )


def reference(number: int, link_id: str = "L1", *, title: str = "") -> Link:
    return Link(
        id=link_id, provider="github", kind="issue", ref=issue(number), role="reference",
        title=title or f"#{number} Ref", added_by="admin:1", added_at=STAMP,
        updated_by="admin:1", updated_at=STAMP,
    )


def pr(number: int, issue_number: int, link_id: str = "L2") -> Link:
    return Link(
        id=link_id, provider="github", kind="pr",
        ref=f"https://github.com/{REPO}/pull/{number}", role="work",
        title=f"PR #{number}", issue=issue(issue_number), status="open", phase="review",
        phase_at=STAMP, added_by="Codex", added_at=STAMP, updated_by="Codex",
        updated_at=STAMP,
    )


class ParserTests(unittest.TestCase):
    def test_target_suffix_and_new_lines_parse(self):
        text = ("LINK: #12 as work in 82 — Fix login\n"
                "ASSIGN: @Codex #12 as developer effort high in 82\n"
                "UNASSIGN: @Codex #12 as developer in 82\n"
                "PHASE: #12 blocked in 82 — waiting on CI\n"
                "UNLINK: #31 in 81\n"
                "UNLINK: L4 in #82")
        lines = parse_lines(text)
        self.assertEqual(len(lines), 6, lines)
        self.assertEqual(type(lines[0]).__name__, "LinkLine")
        self.assertEqual((lines[0].ref, lines[0].role, lines[0].title,
                          lines[0].target), ("#12", "work", "Fix login", 82))
        self.assertEqual(type(lines[1]).__name__, "AssignLine")
        self.assertEqual((lines[1].agent, lines[1].role, lines[1].effort,
                          lines[1].target), ("Codex", "developer", "high", 82))
        self.assertEqual(type(lines[2]).__name__, "UnassignLine")
        self.assertEqual((lines[2].agent, lines[2].ref, lines[2].role,
                          lines[2].target), ("Codex", "#12", "developer", 82))
        self.assertEqual(type(lines[3]).__name__, "PhaseLine")
        self.assertEqual((lines[3].ref, lines[3].phase, lines[3].reason,
                          lines[3].target), ("#12", "blocked", "waiting on CI", 82))
        self.assertEqual(type(lines[4]).__name__, "UnlinkLine")
        self.assertEqual((lines[4].ref, lines[4].target), ("#31", 81))
        self.assertEqual((lines[5].ref, lines[5].target), ("L4", 82))

    def test_malformed_targets_are_refused_not_dropped(self):
        _lines, refused = parse_lines_with_refusals(
            "UNLINK: #12 in x\nUNASSIGN: @Codex #12 in\n"
            "LINK: #12 as work in 0\nPHASE: #12 blocked in")
        self.assertEqual(len(refused), 4, refused)
        for line, why in refused:
            self.assertIn("malformed", why.lower(), (line, why))

    def test_untargeted_lines_still_parse_as_before(self):
        lines = parse_lines("LINK: #12\nASSIGN: @Codex #12 as developer\nPHASE: #12 review")
        self.assertEqual([getattr(line, "target", 0) for line in lines], [0, 0, 0])


class HomeControlCase(HomeCase):
    async def seed_home(self, channel, *, topics, approvals=(), extra_projects=None):
        store = channel.state_link.store
        members = {"Hermes": {"roles": ["coordinator"]},
                   "Codex": {"roles": ["developer"]},
                   "Reasonix": {"roles": ["developer"]}}
        pairs = [(None, tid) for tid in topics]
        project = ProjectSettings(
            key="app", repo=REPO, cwd=self._ws.name, topics=pairs, members=members)
        project.home_topic = HOME
        project.home_coordination = True
        project.topic_members = {pair: members for pair in pairs}
        record = project_to_record(
            project, updated_by="admin", updated_at=STAMP, home_chat_id=GROUP)
        await store.write(K.project("app"), record)
        for tid, links in topics.items():
            topic = Topic(
                topic_id=tid, chat_id=GROUP, title=f"Topic {tid}", status="open",
                opened_by="admin", opened_at=STAMP, last_activity=STAMP,
                links=[link.to_dict() for link in links])
            await store.write(K.topic(tid), topic.to_dict())
        for key, info in (extra_projects or {}).items():
            other = ProjectSettings(
                key=key, repo=info["repo"], cwd=self._ws.name,
                topics=[(None, tid) for tid in info["topics"]], members=members)
            other.topic_members = {(None, tid): members for tid in info["topics"]}
            orec = project_to_record(
                other, updated_by="admin", updated_at=STAMP, home_chat_id=GROUP)
            await store.write(K.project(key), orec)
            for tid in info["topics"]:
                topic = Topic(
                    topic_id=tid, chat_id=GROUP, title=f"Topic {tid}", status="open",
                    opened_by="admin", opened_at=STAMP, last_activity=STAMP, links=[])
                await store.write(K.topic(tid), topic.to_dict())
        from swarmly.state import approvals as approvals_mod
        for number in approvals:
            await approvals_mod.record_approval(
                store, REPO, number, by="admin:1", source="admin-message", at=STAMP)
        channel._rebuild_router()

    async def home_reply(self, home, text: str, *, message_id: int = 10):
        adapter = home._adapter_for(GROUP, HOME)
        adapter.replies = [text]
        await home.handle_event(self.admin("go", thread_id=HOME, message_id=message_id))
        await self.drain(home)
        await home.state_link.store.refresh()

    def topic(self, home, tid: int) -> Topic:
        return Topic.from_dict(home.state_link.store.read(K.topic(tid)) or {})

    def link_of(self, home, tid: int, number: int, role: str = "work"):
        for link in self.topic(home, tid).links:
            if link.role == role and link.ref == issue(number):
                return link
        return None

class RequestRoundTripTests(unittest.TestCase):
    def test_targets_and_new_lines_survive_a_lease_holder_request(self):
        from swarmly.state.links import (AssignLine, LinkLine, PhaseLine, UnassignLine,
                                         UnlinkLine)
        from swarmly.telegram.state_link import StateLink
        lines = [
            LinkLine("#12", "work", "Fix", 82),
            AssignLine("Codex", "#12", "developer", "high", 82),
            UnassignLine("Codex", "#12", "developer", 82),
            PhaseLine("#12", "blocked", "waiting on CI", 82),
            UnlinkLine("#12", 82),
        ]
        payload = {"lines": StateLink._encode_request_lines(lines)}
        decoded, malformed = StateLink._decode_request_lines(payload)
        self.assertEqual(malformed, [])
        self.assertEqual(decoded, lines)

    def test_a_bad_target_in_a_request_is_refused_not_dropped(self):
        from swarmly.telegram.state_link import StateLink
        payload = {"lines": [{"kind": "unlink", "ref": "#12", "target": -1}]}
        decoded, malformed = StateLink._decode_request_lines(payload)
        self.assertEqual(decoded, [])
        self.assertEqual(len(malformed), 1)
        self.assertIn("target", malformed[0][1])


class HomeAssignStopTests(HomeControlCase):
    def test_home_assigns_unassigns_and_blocks_work_in_a_work_topic(self):
        home = self.make_channel("Hermes", replies=[""])
        self.start(home)

        async def go():
            store = home.state_link.store
            await store.claim_lease(10 ** 6)
            await self.seed_home(home, topics={
                HOME: [], T1: [work(12, assignees=[])], T2: []}, approvals=(12,))
            await store.write(K.build(REPO, 12), {
                "repo": REPO, "number": 12, "agent": "Codex", "chat": GROUP,
                "topic": T1, "since": 1.0, "claim": "c1"})
            await store.refresh()
            await self.home_reply(
                home,
                "ASSIGN: @Codex #12 as developer\n"
                "PHASE: #12 blocked — waiting on CI")
            link = self.link_of(home, T1, 12)
            self.assertIsNotNone(link, "home's assignment did not reach the work topic")
            self.assertEqual([(a.agent, a.role) for a in link.assignees],
                             [("Codex", "developer")])
            self.assertEqual(link.phase, "blocked")
            self.assertEqual(link.blocked_on, "waiting on CI")
            self.assertIsNone(store.read(K.build(REPO, 12)),
                              "blocking from home must end the build record")
            self.assertTrue(any("stop building" in t for t in self.sent_texts(home)),
                            self.sent_texts(home))
            self.assertEqual(self.topic(home, HOME).links, [])
            self.assertFalse(any("refused" in t.lower() for t in self.sent_texts(home)),
                             self.sent_texts(home))

            await self.home_reply(home, "UNASSIGN: @Codex #12 as developer",
                                  message_id=11)
            link = self.link_of(home, T1, 12)
            self.assertEqual(link.assignees, [], "unassign from home kept the assignment")
            self.assertEqual(link.phase, "blocked")
            self.assertEqual(link.blocked_on, "waiting on CI")

        run(go())

    def test_home_can_target_a_topic_explicitly_for_assign_and_reassign(self):
        home = self.make_channel("Hermes", replies=[""])
        self.start(home)

        async def go():
            store = home.state_link.store
            await store.claim_lease(10 ** 6)
            await self.seed_home(home, topics={
                HOME: [], T1: [work(12, assignees=[])],
                T2: [work(13, "L1", assignees=[])]}, approvals=(12, 13))
            await store.refresh()
            await self.home_reply(
                home, "ASSIGN: @Reasonix #13 as developer in 82")
            self.assertIsNone(self.link_of(home, T1, 13))
            link = self.link_of(home, T2, 13)
            self.assertIsNotNone(link)
            self.assertEqual([(a.agent, a.role) for a in link.assignees],
                             [("Reasonix", "developer")])

        run(go())
    def test_home_unassign_without_role_removes_every_role_for_the_agent(self):
        home = self.make_channel("Hermes", replies=[""])
        self.start(home)

        async def go():
            store = home.state_link.store
            await store.claim_lease(10 ** 6)
            await self.seed_home(home, topics={
                HOME: [],
                T1: [work(12, "L1", assignees=[assignment("Codex", "developer"),
                                               assignment("Codex", "reviewer")])],
                T2: []}, approvals=(12,))
            await store.refresh()
            await self.home_reply(home, "UNASSIGN: @Codex #12")
            self.assertEqual(self.link_of(home, T1, 12).assignees, [])
            await self.home_reply(home, "UNASSIGN: @Codex #12", message_id=11)
            self.assertTrue(any("not assigned" in t.lower()
                                for t in self.sent_texts(home)),
                            self.sent_texts(home))

        run(go())


class HomeRequestTests(HomeControlCase):
    def test_home_targeted_line_reaches_a_lease_holder_on_another_bot(self):
        home = self.make_channel("Hermes", replies=[""])
        holder = self.make_channel("Claudebot", replies=[""], role="coordinator")
        self.start(home, holder)

        async def go():
            home_store = home.state_link.store
            holder_store = holder.state_link.store
            await holder_store.claim_lease(10 ** 6)
            await self.seed_home(holder, topics={
                HOME: [], T1: [work(12, "L1", assignees=[])], T2: []},
                approvals=(12,))
            home._rebuild_router()
            holder._rebuild_router()
            await home_store.refresh()
            await holder_store.refresh()
            adapter = home._adapter_for(GROUP, HOME)
            adapter.replies = ["ASSIGN: @Codex #12 as developer in 81"]
            await home.handle_event(self.admin("assign it", thread_id=HOME,
                                               message_id=40))
            await self.drain(home)
            requests = [k for k in home_store.keys() if k.startswith("request/")]
            self.assertTrue(requests, "home did not write a request without the lease")
            await holder.state_link.process_requests()
            await home_store.refresh()
            link = self.link_of(home, T1, 12)
            self.assertIsNotNone(link, "lease holder did not apply the targeted request")
            self.assertEqual([(a.agent, a.role) for a in link.assignees],
                             [("Codex", "developer")],
                             "lease holder did not apply the targeted request")

        run(go())


class HomeLinkTests(HomeControlCase):
    def test_home_relinks_work_and_tracking_in_one_step(self):
        home = self.make_channel("Hermes", replies=[""])
        self.start(home)

        async def go():
            store = home.state_link.store
            await store.claim_lease(10 ** 6)
            await self.seed_home(home, topics={
                HOME: [],
                T1: [work(12, "L1", phase="review", assignees=[assignment("Codex")]),
                     pr(13, 12, "L2"),
                     tracking(30, "L3", reviewers=[assignment("Codex", "reviewer")])],
                T2: [],
            }, approvals=(12, 30))
            await store.refresh()
            await self.home_reply(
                home, "LINK: #12 as work in 82\nLINK: #30 as tracking in 82")
            moved = self.link_of(home, T2, 12)
            self.assertIsNotNone(moved, "work was not relinked to topic 82")
            self.assertEqual(moved.phase, "review")
            self.assertEqual([(a.agent, a.role) for a in moved.assignees],
                             [("Codex", "developer")])
            moved_pr = [l for l in self.topic(home, T2).links if l.kind == "pr"]
            self.assertEqual([l.ref.rsplit("/", 1)[-1] for l in moved_pr], ["13"],
                             "the issue's PR did not move with it")
            old = self.link_of(home, T1, 12, role="reference")
            self.assertIsNotNone(old,
                                 "the old topic must keep a reference, not open work")
            old_pr = [l for l in self.topic(home, T1).links
                      if l.kind == "pr" and l.ref.rsplit("/", 1)[-1] == "13"]
            self.assertEqual(old_pr[0].role, "reference")

            moved_tracking = self.link_of(home, T2, 30, role="tracking")
            self.assertIsNotNone(moved_tracking,
                                 "tracking was not relinked to topic 82")
            self.assertEqual([(a.agent, a.role) for a in moved_tracking.reviewers],
                             [("Codex", "reviewer")])
            old_tracking = self.link_of(home, T1, 30, role="tracking")
            self.assertIsNone(old_tracking)
            self.assertEqual(self.link_of(home, T1, 30, role="reference").role,
                             "reference")
            self.assertTrue(any("Moved #12" in t for t in self.sent_texts(home)),
                            self.sent_texts(home))

        run(go())

    def test_home_unlinks_removes_the_link_and_stops_the_build(self):
        home = self.make_channel("Hermes", replies=[""])
        self.start(home)

        async def go():
            store = home.state_link.store
            await store.claim_lease(10 ** 6)
            await self.seed_home(home, topics={
                HOME: [],
                T1: [work(12, "L1", assignees=[assignment("Codex")]),
                     reference(31, "L2")],
                T2: [work(13, "L1", assignees=[assignment("Codex")])],
            }, approvals=(12, 13, 31))
            await store.write(K.build(REPO, 12), {
                "repo": REPO, "number": 12, "agent": "Codex", "chat": GROUP,
                "topic": T1, "since": 1.0, "claim": "c2"})
            await store.refresh()
            await self.home_reply(
                home, "UNLINK: #12 in 81\nUNLINK: #31")
            self.assertIsNone(self.link_of(home, T1, 12),
                              "unlinked work is still in topic 81")
            self.assertIsNone(self.link_of(home, T1, 31),
                              "unlinked reference is still in topic 81")
            self.assertIsNotNone(self.link_of(home, T2, 13),
                                 "unlinking #12 touched another topic's work")
            self.assertIsNone(store.read(K.build(REPO, 12)),
                              "unlinking work must end its build record")
            self.assertTrue(any("stop building" in t for t in self.sent_texts(home)),
                            self.sent_texts(home))
            self.assertFalse(any("refused" in t.lower() for t in self.sent_texts(home)),
                             self.sent_texts(home))

        run(go())

    def test_home_links_new_item_to_existing_topic_and_can_relink_by_unlink_link(self):
        home = self.make_channel("Hermes", replies=[""])
        self.start(home)

        async def go():
            store = home.state_link.store
            await store.claim_lease(10 ** 6)
            await self.seed_home(home, topics={
                HOME: [], T1: [], T2: []}, approvals=(40, 41))
            await store.refresh()
            await self.home_reply(home, "LINK: #40 as work in 82 — Fresh item")
            link = self.link_of(home, T2, 40)
            self.assertIsNotNone(link, "home could not link new work into topic 82")
            self.assertEqual(link.phase, "development")
            self.assertEqual(link.title, "Fresh item")
            self.assertIsNone(self.link_of(home, HOME, 40))

            # unlink + link moves it to 81 in two lines, in order
            await self.home_reply(
                home, "UNLINK: #40 in 82\nLINK: #40 as work in 81 — Moved",
                message_id=11)
            self.assertIsNone(self.link_of(home, T2, 40))
            moved = self.link_of(home, T1, 40)
            self.assertIsNotNone(moved)
            self.assertEqual(moved.title, "Moved")

        run(go())

    def test_home_unlinks_by_link_id_or_title_and_stops_builds(self):
        home = self.make_channel("Hermes", replies=[""])
        self.start(home)

        async def go():
            store = home.state_link.store
            await store.claim_lease(10 ** 6)
            await self.seed_home(home, topics={
                HOME: [],
                T1: [work(12, "L1", assignees=[assignment("Codex")],
                          title="BugTitle")],
                T2: [work(13, "L1", assignees=[assignment("Codex")],
                          title="OtherTitle")],
            }, approvals=(12, 13))
            for number, tid in ((12, T1), (13, T2)):
                await store.write(K.build(REPO, number), {
                    "repo": REPO, "number": number, "agent": "Codex",
                    "chat": GROUP, "topic": tid, "since": 1.0,
                    "claim": f"c{number}"})
            await store.refresh()
            await self.home_reply(
                home, "UNLINK: L1 in 81\nUNLINK: OtherTitle in 82")
            self.assertIsNone(self.link_of(home, T1, 12))
            self.assertIsNone(self.link_of(home, T2, 13))
            self.assertIsNone(store.read(K.build(REPO, 12)),
                              "UNLINK by link id must end the build record")
            self.assertIsNone(store.read(K.build(REPO, 13)),
                              "UNLINK by title must end the build record")
            stops = [t for t in self.sent_texts(home) if "stop building" in t]
            self.assertEqual(len(stops), 2, self.sent_texts(home))
            self.assertFalse(any("refused" in t.lower()
                                 for t in self.sent_texts(home)),
                             self.sent_texts(home))

        run(go())

    def test_home_targeted_link_then_untargeted_follow_up_in_one_reply(self):
        home = self.make_channel("Hermes", replies=[""])
        self.start(home)

        async def go():
            store = home.state_link.store
            await store.claim_lease(10 ** 6)
            await self.seed_home(home, topics={
                HOME: [], T1: [], T2: []}, approvals=(40,))
            await store.refresh()
            await self.home_reply(
                home,
                "LINK: #40 as work in 82\n"
                "ASSIGN: @Codex #40 as developer\n"
                "PHASE: #40 blocked — waiting on CI")
            link = self.link_of(home, T2, 40)
            self.assertIsNotNone(link, "targeted LINK did not create the work link")
            self.assertEqual([(a.agent, a.role) for a in link.assignees],
                             [("Codex", "developer")])
            self.assertEqual(link.phase, "blocked")
            self.assertEqual(link.blocked_on, "waiting on CI")
            self.assertFalse(any("refused" in t.lower()
                                 for t in self.sent_texts(home)),
                             self.sent_texts(home))

            await self.home_reply(
                home, "LINK: #40 as work in 81\nPHASE: #40 review",
                message_id=11)
            moved = self.link_of(home, T1, 40)
            self.assertIsNotNone(moved, "relink + follow-up did not move the item")
            self.assertEqual(moved.phase, "review")
            self.assertEqual([(a.agent, a.role) for a in moved.assignees],
                             [("Codex", "developer")])
            self.assertEqual(self.link_of(home, T2, 40, role="reference").role,
                             "reference")
            self.assertFalse(any("refused" in t.lower()
                                 for t in self.sent_texts(home)),
                             self.sent_texts(home))

        run(go())


class HomeControlRefusalTests(HomeControlCase):
    def test_home_work_link_without_a_target_stays_refused_and_home_has_no_work(self):
        home = self.make_channel("Hermes", replies=[""])
        self.start(home)

        async def go():
            store = home.state_link.store
            await store.claim_lease(10 ** 6)
            await self.seed_home(home, topics={HOME: [], T1: [], T2: []},
                                 approvals=(12,))
            await store.refresh()
            await self.home_reply(home, "LINK: #12 as work")
            self.assertEqual(self.topic(home, HOME).links, [])
            self.assertTrue(any("home topic" in t.lower() and "refused" in t.lower()
                                for t in self.sent_texts(home)),
                            self.sent_texts(home))

        run(go())

    def test_home_error_on_bad_target_levels_no_change(self):
        home = self.make_channel("Hermes", replies=[""])
        self.start(home)

        async def go():
            store = home.state_link.store
            await store.claim_lease(10 ** 6)
            await self.seed_home(home, topics={
                HOME: [], T1: [work(12, "L1", assignees=[])],
                T2: [work(13, "L1", assignees=[])]},
                approvals=(12, 13),
                extra_projects={"other": {"repo": "org/other", "topics": [90]}})
            await store.refresh()
            # Another project's topic, the home topic itself, and an unknown topic
            await self.home_reply(
                home,
                "PHASE: #12 blocked in 90\nPHASE: #12 blocked in 80\n"
                "PHASE: #12 blocked in 999")
            link = self.link_of(home, T1, 12)
            self.assertEqual(link.phase, "development")
            notes = " ".join(self.sent_texts(home))
            self.assertIn("refused", notes.lower())
            self.assertTrue(any("not a work topic" in t.lower()
                                for t in self.sent_texts(home)),
                            self.sent_texts(home))

        run(go())

    def test_home_refuses_unapproved_work_link_and_leaves_target_unchanged(self):
        home = self.make_channel("Hermes", replies=[""])
        self.start(home)

        async def go():
            store = home.state_link.store
            await store.claim_lease(10 ** 6)
            await self.seed_home(home, topics={HOME: [], T1: [], T2: []},
                                 approvals=())
            await store.refresh()
            await self.home_reply(home, "LINK: #99 as work in 82")
            self.assertIsNone(self.link_of(home, T2, 99))
            self.assertTrue(any("not approved" in t.lower()
                                for t in self.sent_texts(home)),
                            self.sent_texts(home))

        run(go())

    def test_ambiguous_untargeted_home_line_needs_the_topic_id(self):
        home = self.make_channel("Hermes", replies=[""])
        self.start(home)

        async def go():
            store = home.state_link.store
            await store.claim_lease(10 ** 6)
            await self.seed_home(home, topics={
                HOME: [],
                T1: [work(12, "L1", assignees=[])],
                T2: [work(12, "L1", assignees=[])]},
                approvals=(12,))
            await store.refresh()
            await self.home_reply(home, "PHASE: #12 blocked")
            self.assertEqual(self.link_of(home, T1, 12).phase, "development")
            self.assertEqual(self.link_of(home, T2, 12).phase, "development")
            self.assertTrue(any("more than one topic" in t.lower()
                                for t in self.sent_texts(home)),
                            self.sent_texts(home))
            await self.home_reply(home, "PHASE: #12 blocked in 81", message_id=11)
            self.assertEqual(self.link_of(home, T1, 12).phase, "blocked")
            self.assertEqual(self.link_of(home, T2, 12).phase, "development")

        run(go())

    def test_a_work_topic_coordinator_cannot_target_another_topic(self):
        home = self.make_channel("Hermes", replies=[""])
        self.start(home)

        async def go():
            store = home.state_link.store
            await store.claim_lease(10 ** 6)
            await self.seed_home(home, topics={
                HOME: [], T1: [work(12, "L1", assignees=[])],
                T2: [work(13, "L1", assignees=[])]},
                approvals=(12, 13))
            await store.refresh()
            adapter = home._adapter_for(GROUP, T1)
            adapter.replies = ["PHASE: #12 blocked in 82"]
            await home.handle_event(self.admin(
                "block #12", thread_id=T1, message_id=20))
            await self.drain(home)
            await store.refresh()
            self.assertEqual(self.link_of(home, T1, 12).phase, "development")
            self.assertEqual(self.link_of(home, T2, 13).phase, "development")
            self.assertTrue(any("only the home coordinator" in t.lower()
                                for t in self.sent_texts(home)),
                            self.sent_texts(home))

        run(go())


class HomeControlDocsTests(unittest.TestCase):
    def test_coordinator_rolebook_and_protocol_document_home_control(self):
        from swarmly.telegram.roles import load_role
        role = load_role("coordinator").instructions
        for needle in ("UNLINK:", "UNASSIGN:", "in <topic id>"):
            self.assertIn(needle, role)
        protocol = (Path(__file__).resolve().parent.parent / "docs" / "telegram"
                    / "PROTOCOL.md").read_text(encoding="utf-8")
        for needle in ("UNLINK:", "UNASSIGN:", "in <topic id>"):
            self.assertIn(needle, protocol)


if __name__ == "__main__":
    unittest.main()
