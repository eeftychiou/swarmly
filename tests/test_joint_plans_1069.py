"""Acceptance tests for #1069: home and topic coordinators plan together, home decides.

Driven through the topic/home reply, message delivery and build start paths; the parent
run fails on assertions about plans, placement, assignment checks and timeouts.
"""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from swarmly.state import approvals as approvals_mod
from swarmly.state import keys as K
from swarmly.state.records import Assignment, Binding, Link, Topic, now_iso
from swarmly.telegram.adapters import EchoAdapter
from swarmly.telegram.adapters.base import AdapterReply
from swarmly.telegram.config import GitHubSettings
from swarmly.telegram.projects import ProjectSettings, project_to_record
from swarmly.telegram.presence import Presence, Pulse
from tests.aio import run
from tests.test_state_store import Clock as StoreClock, FakeGroup
from tests.test_swarm_projects import _make_store_channel
from tests.test_telegram_channel import ADMIN_ID, GROUP, event
from tests.test_topic_open import TopicBot

REPO = "org/app"
HOME, TOPIC, TOPIC2 = 80, 81, 82
HANDLES = {"Hermes": "HermesBot", "Codex": "CodexBot",
           "Antigravity": "AntigravityBot", "Reasonix": "ReasonixBot"}
ROLES = {"Hermes": "coordinator", "Codex": "coordinator",
         "Antigravity": "developer", "Reasonix": "coordinator"}
STAMP = "2026-12-25T00:00:00Z"


def plan_key(repo, number):
    return f"plan/{str(repo).lower()}#{int(number)}"


class Recorder(EchoAdapter):
    def __init__(self, alias):
        super().__init__(alias)
        self.replies = []
        self.seen = []

    async def respond(self, message):
        self.seen.append(message)
        text = self.replies.pop(0) if self.replies else "NO_REPLY"
        return AdapterReply(text=text, ok=True, meta={"input_tokens": 1000})


async def _same(incoming, path=None, event=None):
    return incoming


async def _no_folder(*args, **kwargs):
    return None


class PlanCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.clock = StoreClock()
        self.group = FakeGroup(self.clock)
        self.channels = {}
        self.adapters = {}

    def make_channel(self, alias, *, role=None):
        members = {a: {"roles": [ROLES[a]]} for a in HANDLES}
        roster = {a: {"roles": [ROLES[a]]} for a in HANDLES}
        project = {
            "repo": REPO, "topics": [HOME, TOPIC, TOPIC2],
            "members": members,
        }
        ch = _make_store_channel(
            tmp_dir=Path(self._tmp.name), alias=alias, bot_name=HANDLES[alias],
            role=role or ROLES[alias], group=self.group,
            peers={a: h for a, h in HANDLES.items() if a != alias},
            projects={"app": project},
            workspace={"root": self._tmp.name},
            extra={"adapter": {"cwd": self._tmp.name},
                   "limits": {"min_seconds_between_messages": 0,
                              "min_seconds_between_agent_turns": 0}},
            fake_add_clone=False)
        adapter = Recorder(alias)
        ch.adapter = adapter
        ch._adapter_for = lambda chat, thread, a=adapter: a
        ch._adapter = adapter
        ch._topic_adapter = lambda workdir, suffix, a=adapter: a
        ch._workdir_for = lambda chat, thread, create=True: Path(self._tmp.name)
        ch._with_dev_env = _same
        ch.resolve_topic_folder = _no_folder
        ch.project_auto_pause_reason = lambda key, now=None: ""
        ch._wall = self.group.clock
        ch.presence_clock = self.group.clock
        ch._presence = Presence(self.clock(), down_after=60.0, grace=0.0)
        ch._clock = lambda: self.clock()
        ch.is_coordinator = lambda *_a, **_k: True
        ch.bot = TopicBot()
        for tid, title in ((HOME, "Home"), (TOPIC, "Login fixes"),
                           (TOPIC2, "Billing fixes")):
            ch.topics.remember(GROUP, tid, title)
        self.channels[alias] = ch
        self.adapters[alias] = adapter
        return ch

    async def seed(self, *, approvals=(), topics=(), links=None, home_coordination=True,
                   builds=(), lease_alias="Hermes"):
        home = self.channels["Hermes"]
        store = home.state_link.store
        for ch in self.channels.values():
            await ch.state_link.store.start()
        await self.channels[lease_alias].state_link.store.claim_lease(10 ** 6)
        members = {a: {"roles": [ROLES[a]]} for a in HANDLES}
        def roster(coord):
            return {a: {"roles": ([ROLES[a]] if a == coord else ["developer"])}
                    for a in HANDLES}
        project = ProjectSettings(
            key="app", repo=REPO, cwd=self._tmp.name,
            topics=[(None, HOME), (None, TOPIC), (None, TOPIC2)], members=members)
        project.home_topic = HOME
        project.home_coordination = home_coordination
        project.topic_members = {(None, HOME): roster("Hermes"),
                                 (None, TOPIC): roster("Codex"),
                                 (None, TOPIC2): roster("Reasonix")}
        await store.write(K.project("app"), project_to_record(
            project, updated_by="admin", updated_at=STAMP, home_chat_id=GROUP))
        for tid, title in ((HOME, "Home"), (TOPIC, "Login fixes"),
                           (TOPIC2, "Billing fixes")):
            rec_links = list((links or {}).get(tid, ()))
            await store.write(K.topic(tid), Topic(
                topic_id=tid, chat_id=GROUP, title=title, status="open",
                opened_by="admin", opened_at=STAMP, last_activity=STAMP,
                links=list(rec_links)).to_dict())
        for repo, number in approvals:
            await approvals_mod.record_approval(store, repo, number,
                                                by="admin:1", source="message")
        for repo, number, topic in builds:
            await store.write(K.build(repo, number), {
                "repo": repo, "number": int(number), "agent": "Codex",
                "chat": GROUP, "topic": int(topic), "since": 1_800_000_000.0,
                "claim": f"c-{number}"})
        await store.refresh()
        for ch in self.channels.values():
            await ch.state_link.store.refresh()
            ch._rebuild_router()
        return store

    async def drain(self, channel):
        for _ in range(80):
            await asyncio.sleep(0)
        pending = [t for t in channel._self_tasks if not t.done()]
        if pending:
            await asyncio.gather(*pending)
        await asyncio.sleep(0)

    def admin(self, text, *, thread_id=TOPIC, message_id=1):
        return event(text, author_id=ADMIN_ID, username="admin", is_bot=False,
                     thread_id=thread_id, message_id=message_id)

    async def send_lines(self, alias, text, *, thread_id, message_id=1):
        ch = self.channels[alias]
        self.adapters[alias].replies = [text]
        await ch.handle_event(self.admin("coordinator, update", thread_id=thread_id,
                                         message_id=message_id))
        await self.drain(ch)

    async def beat(self, alias, *, now=None):
        ch = self.channels[alias]
        moment = self.clock() if now is None else float(now)
        await ch.state_link.beat(now=moment)
        await self.drain(ch)

    def sent_texts(self, alias):
        return [row["text"] for row in self.channels[alias]._test_sender.sent]

    def presence(self, alias, *, up=(), down=(), frozen=()):
        ch = self.channels[alias]
        now = self.clock()
        for who in up:
            ch._presence.note(Pulse(alias=who, at=now))
        for who in down:
            ch._presence.note(Pulse(alias=who, at=now - 120.0))
        for who in frozen:
            ch._presence.note(Pulse(alias=who, at=now, frozen=True))

    def make_link(self, number, *, tid=TOPIC, placement="", role="work",
                  status="open", phase="development", depends_on=(), deps_error="",
                  agents=(), title=None, reason="", issue=True):
        stamp = now_iso()
        link = Link(
            id=f"L{number}", provider="github", kind="issue",
            ref=f"https://github.com/{REPO}/{'issues' if issue else 'pull'}/{number}",
            role=role, title=title or f"#{number}", status=status, phase=phase,
            phase_at=stamp,
            assignees=[Assignment(agent=a, role="developer", assigned_by="admin:1",
                                  assigned_at=stamp) for a in agents],
            added_by="admin:1", added_at=stamp, updated_by="admin:1", updated_at=stamp,
            depends_on=list(depends_on), deps_error=deps_error,
            reason=reason)
        if placement:
            link.placement = placement
        return link

    async def dev_start(self, number, *, thread_id=TOPIC, text=None):
        ch = self.channels["Antigravity"]
        before = len(self.adapters["Antigravity"].seen)
        phrase = text or f"@AntigravityBot: build #{number}."
        await ch.handle_event(event(
            phrase, author_id=202, username="CodexBot", is_bot=True,
            thread_id=thread_id, message_id=700 + int(number) % 100))
        await self.drain(ch)
        return len(self.adapters["Antigravity"].seen) > before

    def work_links(self, store, number, tid=TOPIC):
        data = store.read(K.topic(tid)) or {}
        return [lk for lk in data.get("links") or ()
                if lk.get("role") == "work"
                and str(lk.get("ref") or "").endswith(f"/issues/{number}")]

    def plan_post_count(self, alias):
        ch = self.channels[alias]
        return sum(1 for row in ch.bot.sent
                   if "📋 Plan" in str(row.get("text") or "")
                   or "⚙️ 📌 Plan" in str(row.get("text") or ""))


class PlanFlowTests(PlanCase):
    def test_plan_holds_several_items_refuses_unapproved_by_name_and_places_on_accept(self):
        self.make_channel("Hermes")
        self.make_channel("Codex")
        self.make_channel("Antigravity")

        async def go():
            store = await self.seed(approvals=[(REPO, 101), (REPO, 102)],
                                    builds=[("other/repo", 99, TOPIC2)])
            await self.send_lines(
                "Codex",
                "PLAN: #101\n"
                "#101 @Antigravity as developer effort high\n"
                "#102 @Codex as developer effort medium\n"
                "#103 @Codex as developer effort low",
                thread_id=TOPIC, message_id=10)
            plan = store.read(plan_key(REPO, 101)) or {}
            self.assertEqual(plan.get("number"), 101, plan)
            self.assertEqual([it["number"] for it in plan.get("items") or ()],
                             [101, 102], plan.get("items"))
            notice = "\n".join(self.sent_texts("Codex"))
            self.assertIn("#103", notice, notice)
            self.assertIn("not approved", notice.lower())
            self.assertEqual(self.plan_post_count("Codex"), 1,
                             self.channels["Codex"].bot.sent)
            self.assertEqual(self.plan_post_count("Hermes"), 0,
                             "home posted a separate plan post")
            # Home gets the plan with topic table and #1067 build records.
            self.channels["Hermes"]._adapter.replies = ["PLAN OK: #101"]
            await self.beat("Hermes", now=self.clock() + 1)
            prompts = [m.text for m in self.adapters["Hermes"].seen]
            self.assertTrue(prompts, "home was not asked about the plan")
            prompt = prompts[-1]
            self.assertIn("PLAN: #101", prompt)
            self.assertIn("Topic table", prompt)
            self.assertIn("Build records (#1067)", prompt)
            self.assertIn("other/repo#99", prompt)
            # Topic receives the answer; the plan is accepted and items are placed.
            await self.beat("Codex", now=self.clock() + 2)
            plan = store.read(plan_key(REPO, 101)) or {}
            self.assertEqual(plan.get("status"), "accepted", plan)
            for num in (101, 102):
                links = self.work_links(store, num)
                self.assertEqual(len(links), 1, (num, links))
                self.assertEqual(links[0].get("placement"), "plan", links[0])
            self.assertEqual(self.work_links(store, 103), [])
            self.assertTrue(await self.dev_start(101, thread_id=TOPIC),
                            "an item placed by the accepted plan did not start")
            self.assertEqual(self.plan_post_count("Codex"), 1,
                             "plan updates posted a second topic message")
            self.assertTrue(self.channels["Codex"].bot.edits,
                            "plan post was not edited in place")

        run(go())


class PlanProtocolTests(PlanCase):
    def test_fifth_plan_message_is_refused_and_plan_messages_do_not_count_for_the_loop_stop(self):
        self.make_channel("Hermes")
        self.make_channel("Codex")

        async def go():
            store = await self.seed(approvals=[(REPO, 201), (REPO, 202)])
            await self.send_lines(
                "Codex",
                "PLAN: #201\n"
                "#201 @Antigravity as developer effort high\n"
                "#202 @Codex as developer effort medium after #201",
                thread_id=TOPIC, message_id=10)
            self.adapters["Hermes"].replies = [
                "PLAN: #201\n"
                "#201 @Codex as developer effort high\n"
                "#202 @Antigravity as developer effort medium after #201\n"
                "REASON: balance the load"]
            await self.beat("Hermes", now=self.clock() + 1)
            self.assertEqual((store.read(plan_key(REPO, 201)) or {}).get("status"),
                             "pending_topic")
            # Topic objects once while receiving home's changed plan.
            self.adapters["Codex"].replies = [
                "PLAN: #201\n"
                "#201 @Antigravity as developer effort high\n"
                "#202 @Codex as developer effort medium after #201\n"
                "REASON: Antigravity knows this code"]
            await self.beat("Codex", now=self.clock() + 2)
            plan = store.read(plan_key(REPO, 201)) or {}
            self.assertEqual(plan.get("status"), "pending_home", plan)
            self.assertTrue(plan.get("objected"))
            self.assertEqual(plan.get("messages"), 3, plan)
            # Home's next answer is final.
            self.adapters["Hermes"].replies = [
                "PLAN: #201\n"
                "#201 @Codex as developer effort high\n"
                "#202 @Antigravity as developer effort medium after #201\n"
                "REASON: final"]
            await self.beat("Hermes", now=self.clock() + 3)
            await self.beat("Codex", now=self.clock() + 4)
            plan = store.read(plan_key(REPO, 201)) or {}
            self.assertEqual(plan.get("status"), "accepted", plan)
            self.assertEqual(plan.get("messages"), 4, plan)
            # A fifth message on the same plan is refused in code.
            before_edits = len(self.channels["Codex"].bot.edits)
            await self.send_lines(
                "Codex",
                "PLAN: #201\n#201 @Antigravity as developer effort high",
                thread_id=TOPIC, message_id=11)
            self.assertEqual(store.read(plan_key(REPO, 201)).get("messages"), 4)
            plan = store.read(plan_key(REPO, 201))
            self.assertEqual([it["number"] for it in plan.get("items") or ()],
                             [201, 202])
            self.assertIn("four messages already",
                          "\n".join(self.sent_texts("Codex")).lower())
            # The #982 three-exchange stop does not count plan messages.
            loop = store.read(K.issue_loop(REPO, 201))
            self.assertFalse(loop and int(loop.get("count") or 0) > 0, loop)

        run(go())

    def test_two_topics_planning_the_same_bot_are_seen_together_and_ordered(self):
        self.make_channel("Hermes")
        self.make_channel("Codex")
        self.make_channel("Reasonix")
        self.make_channel("Antigravity")

        async def go():
            store = await self.seed(approvals=[(REPO, 1001), (REPO, 1002)])
            await self.send_lines(
                "Codex",
                "PLAN: #1001\n#1001 @Antigravity as developer effort high",
                thread_id=TOPIC, message_id=10)
            await self.send_lines(
                "Reasonix",
                "PLAN: #1002\n#1002 @Antigravity as developer effort high",
                thread_id=TOPIC2, message_id=11)
            self.adapters["Hermes"].replies = [
                "PLAN OK: #1001\n"
                "PLAN: #1002\n"
                "#1002 @Antigravity as developer effort high after #1001\n"
                "REASON: #1001 goes first"]
            await self.beat("Hermes", now=self.clock() + 1)
            prompts = [m.text for m in self.adapters["Hermes"].seen]
            self.assertTrue(prompts)
            self.assertIn("#1001", prompts[0])
            self.assertIn("#1002", prompts[0],
                          "home did not see the second plan in the same turn")
            await self.beat("Codex", now=self.clock() + 2)
            await self.beat("Reasonix", now=self.clock() + 3)
            await self.beat("Hermes", now=self.clock() + 4)
            plan1 = store.read(plan_key(REPO, 1001)) or {}
            plan2 = store.read(plan_key(REPO, 1002)) or {}
            self.assertEqual(plan1.get("status"), "accepted", plan1)
            self.assertEqual(plan2.get("status"), "accepted", plan2)
            self.assertEqual(plan2["items"][0].get("after"), [f"{REPO}#1001"])
            # #1002 waits for #1001 in the plan order; closing #1001 lets it start.
            self.assertFalse(await self.dev_start(1002, thread_id=TOPIC2),
                             "the later plan item started before the first")
            data = store.read(K.topic(TOPIC)) or {}
            for link in data.get("links") or ():
                if str(link.get("ref") or "").endswith("/issues/1001"):
                    link["status"], link["phase"] = "closed", "done"
            await store.write(K.topic(TOPIC), data)
            await store.refresh()
            self.assertTrue(await self.dev_start(1002, thread_id=TOPIC2),
                            "the ordered plan item did not start after the first closed")

        run(go())


    def test_admin_plan_override_in_home_after_four_messages_runs_once_on_the_holder(self):
        self.make_channel("Hermes")
        self.make_channel("Codex")
        self.make_channel("Reasonix")

        async def go():
            store = await self.seed(approvals=[(REPO, 1301), (REPO, 1302)])
            plan_text = ("PLAN: #1301\n"
                         "#1301 @Antigravity as developer effort high\n"
                         "#1302 @Codex as developer effort low after #1301")
            # Message 1: topic proposal.
            await self.send_lines("Codex", plan_text, thread_id=TOPIC, message_id=10)
            # Message 2: home changed plan.
            self.adapters["Hermes"].replies = [
                "PLAN: #1301\n"
                "#1301 @Codex as developer effort high\n"
                "#1302 @Antigravity as developer effort low after #1301\n"
                "REASON: swap"]
            await self.beat("Hermes", now=self.clock() + 1)
            # Message 3: topic objects once.
            self.adapters["Codex"].replies = [
                "PLAN: #1301\n"
                "#1301 @Antigravity as developer effort high\n"
                "#1302 @Codex as developer effort low after #1301\n"
                "REASON: keep topic plan"]
            await self.beat("Codex", now=self.clock() + 2)
            # Message 4: topic's latest proposal while home has not answered.
            await self.send_lines("Codex", plan_text, thread_id=TOPIC, message_id=11)
            plan = store.read(plan_key(REPO, 1301)) or {}
            self.assertEqual(plan.get("messages"), 4, plan)
            self.assertEqual(plan.get("status"), "pending_home", plan)
            # Admin PLAN OK after the cap: only the lease holder applies it, once.
            before = set(store.keys(K.MESSAGE_PREFIX))
            for idx, alias in enumerate(("Hermes", "Codex", "Reasonix")):
                await self.channels[alias].handle_event(self.admin(
                    "PLAN OK: #1301", thread_id=HOME, message_id=60 + idx))
                await self.drain(self.channels[alias])
            plan = store.read(plan_key(REPO, 1301)) or {}
            self.assertEqual(plan.get("status"), "accepted", plan)
            self.assertEqual(plan.get("messages"), 5, plan)
            new_keys = [k for k in store.keys(K.MESSAGE_PREFIX) if k not in before]
            self.assertEqual(len(new_keys), 1, new_keys)
            new_msg = store.read(new_keys[0]) or {}
            self.assertEqual(new_msg.get("kind"), "PLAN_ANSWER", new_msg)
            self.assertEqual(new_msg.get("from"), "Hermes", new_msg)
            # Admin changed plan after the cap: holder applies it once more.
            before = set(store.keys(K.MESSAGE_PREFIX))
            for idx, alias in enumerate(("Hermes", "Codex", "Reasonix")):
                await self.channels[alias].handle_event(self.admin(
                    "PLAN: #1301\n"
                    "#1301 @Codex as developer effort high\n"
                    "#1302 @Antigravity as developer effort low after #1301\n"
                    "REASON: admin overrides", thread_id=HOME, message_id=70 + idx))
                await self.drain(self.channels[alias])
            plan = store.read(plan_key(REPO, 1301)) or {}
            self.assertEqual(plan.get("status"), "accepted", plan)
            self.assertEqual([it["agent"] for it in plan.get("items") or ()],
                             ["Codex", "Antigravity"])
            self.assertEqual(plan.get("messages"), 6, plan)
            new_keys = [k for k in store.keys(K.MESSAGE_PREFIX) if k not in before]
            self.assertEqual(len(new_keys), 1, new_keys)

        run(go())


class PlacementAndStartTests(PlanCase):
    def test_unplaced_link_becomes_home_request_with_the_topic_as_suggestion(self):
        self.make_channel("Hermes")
        self.make_channel("Codex")
        self.make_channel("Antigravity")

        async def go():
            store = await self.seed(approvals=[(REPO, 301)])
            await self.send_lines("Codex", "LINK: #301 as work",
                                  thread_id=TOPIC, message_id=10)
            await self.channels["Hermes"].state_link.process_requests()
            await self.drain(self.channels["Hermes"])
            self.assertEqual(self.work_links(store, 301), [],
                             "an unplaced LINK became a work link without home")
            req = store.read(K.route(REPO, 301)) or {}
            self.assertEqual((req.get("suggestion") or {}).get("thread"), TOPIC,
                             req)
            self.assertTrue(approvals_mod.is_waiting(store, REPO, 301))
            self.assertIn("#301", "\n".join(self.sent_texts("Codex")))
            self.adapters["Hermes"].replies = ["ROUTE: #301 to 81 | suggested topic"]
            await self.beat("Hermes", now=self.clock() + 1)
            prompt = self.adapters["Hermes"].seen[-1].text
            self.assertIn("Suggested topic", prompt)
            self.assertIn("81", prompt)
            links = self.work_links(store, 301)
            self.assertEqual(len(links), 1, links)
            self.assertEqual(links[0].get("placement"), "route", links[0])
            self.assertFalse(approvals_mod.is_waiting(store, REPO, 301))

        run(go())

    def test_developer_starts_only_in_a_topic_home_placed_it_in_but_review_needs_no_plan(self):
        self.make_channel("Hermes")
        self.make_channel("Codex")
        self.make_channel("Antigravity")

        async def go():
            store = await self.seed(approvals=[(REPO, 302), (REPO, 303)])
            # Unplaced: developer turn is refused, review turn runs.
            self.assertFalse(await self.dev_start(302, thread_id=TOPIC),
                             "an unplaced developer start ran")
            self.assertIsNone(store.read(K.build(REPO, 302)))
            self.assertIn("not placed", "\n".join(self.sent_texts("Antigravity")).lower())
            seen = len(self.adapters["Antigravity"].seen)
            await self.dev_start(302, thread_id=TOPIC,
                                 text="ASSIGN: @Antigravity #302 as qa-tester")
            self.assertGreater(len(self.adapters["Antigravity"].seen), seen,
                               "review/QA needed a plan")
            self.assertIsNone(store.read(K.build(REPO, 302)))
            # A work link home placed by ROUTE may start.
            await store.write(K.topic(TOPIC), {**(store.read(K.topic(TOPIC)) or {}),
                              "links": [self.make_link(302, placement="route").to_dict()]})
            await store.refresh()
            self.assertTrue(await self.dev_start(302, thread_id=TOPIC),
                            "a home-placed item did not start")
            self.assertIsInstance(store.read(K.build(REPO, 302)), dict)
            # Admin asked for #303 in this topic: placement counts.
            await self.channels["Hermes"].handle_event(self.admin(
                "please work on #303", thread_id=TOPIC, message_id=40))
            await self.drain(self.channels["Hermes"])
            self.assertTrue(await self.dev_start(303, thread_id=TOPIC),
                            "an admin-requested item did not start")

        run(go())

    def test_plan_order_and_depends_on_hold_a_step_until_its_dependency_closes(self):
        self.make_channel("Hermes")
        self.make_channel("Codex")
        self.make_channel("Antigravity")

        async def go():
            store = await self.seed(
                approvals=[(REPO, 600), (REPO, 601)],
                links={TOPIC: [
                    self.make_link(599, role="tracking", status=None, phase=None),
                    self.make_link(600, placement="tracking"),
                    self.make_link(601, placement="tracking",
                                   depends_on=[f"{REPO}#600"]),
                ]})
            await self.send_lines(
                "Codex",
                "PLAN: #599\n"
                "#600 @Antigravity as developer effort high\n"
                "#601 @Antigravity as developer effort low after #600",
                thread_id=TOPIC, message_id=10)
            self.adapters["Hermes"].replies = ["PLAN OK: #599"]
            await self.beat("Hermes", now=self.clock() + 1)
            await self.beat("Codex", now=self.clock() + 2)
            plan = store.read(plan_key(REPO, 599)) or {}
            self.assertEqual(plan.get("status"), "accepted", plan)
            # #601 waits for #600 (both Depends on and plan order).
            self.assertFalse(await self.dev_start(601, thread_id=TOPIC),
                             "a waiting plan step started early")
            self.assertIsNone(store.read(K.build(REPO, 601)))
            # Close #600, then #601 may start.
            data = store.read(K.topic(TOPIC)) or {}
            for link in data.get("links") or ():
                if str(link.get("ref") or "").endswith("/issues/600"):
                    link["status"], link["phase"] = "closed", "done"
                    link["placement"] = "tracking"
            await store.write(K.topic(TOPIC), data)
            await store.refresh()
            self.assertTrue(await self.dev_start(601, thread_id=TOPIC),
                            "#601 did not start after #600 closed")
            self.assertIsInstance(store.read(K.build(REPO, 601)), dict)

        run(go())

    def test_assignment_differing_from_the_accepted_plan_is_refused_until_plan_changes(self):
        self.make_channel("Hermes")
        self.make_channel("Codex")
        self.make_channel("Antigravity")

        async def go():
            store = await self.seed(approvals=[(REPO, 700)])
            await self.send_lines(
                "Codex",
                "PLAN: #700\n#700 @Codex as developer effort high",
                thread_id=TOPIC, message_id=10)
            self.adapters["Hermes"].replies = ["PLAN OK: #700"]
            await self.beat("Hermes", now=self.clock() + 1)
            await self.beat("Codex", now=self.clock() + 2)
            await self.send_lines("Codex", "ASSIGN: @Antigravity #700 as developer",
                                  thread_id=TOPIC, message_id=11)
            await self.channels["Hermes"].state_link.process_requests()
            await self.drain(self.channels["Hermes"])
            data = store.read(K.topic(TOPIC)) or {}
            links = [lk for lk in data.get("links") or ()
                     if str(lk.get("ref") or "").endswith("/issues/700")]
            self.assertTrue(links, data)
            self.assertFalse(any(a.get("agent") == "Antigravity"
                                 for lk in links for a in lk.get("assignees") or ()),
                             "a differing developer ASSIGN was accepted")
            notices = "\n".join(self.sent_texts("Codex")
                                 + self.sent_texts("Hermes"))
            self.assertIn("plan names Codex", notices)
            # A changed plan of one line fixes it: home accepts, then the ASSIGN stands.
            await self.send_lines(
                "Codex",
                "PLAN: #700\n#700 @Antigravity as developer effort high\n"
                "REASON: Antigravity takes it",
                thread_id=TOPIC, message_id=12)
            # While the changed plan is pending, the old accepted plan still binds.
            await self.send_lines("Codex", "ASSIGN: @Antigravity #700 as developer",
                                  thread_id=TOPIC, message_id=14)
            await self.channels["Hermes"].state_link.process_requests()
            await self.drain(self.channels["Hermes"])
            data = store.read(K.topic(TOPIC)) or {}
            links = [lk for lk in data.get("links") or ()
                     if str(lk.get("ref") or "").endswith("/issues/700")]
            self.assertFalse(any(a.get("agent") == "Antigravity"
                                 for lk in links for a in lk.get("assignees") or ()),
                             "a pending changed plan let a mismatched ASSIGN through")
            self.adapters["Hermes"].replies = ["PLAN OK: #700"]
            await self.beat("Hermes", now=self.clock() + 3)
            await self.beat("Codex", now=self.clock() + 4)
            await self.send_lines("Codex", "ASSIGN: @Antigravity #700 as developer",
                                  thread_id=TOPIC, message_id=13)
            await self.channels["Hermes"].state_link.process_requests()
            await self.drain(self.channels["Hermes"])
            data = store.read(K.topic(TOPIC)) or {}
            links = [lk for lk in data.get("links") or ()
                     if str(lk.get("ref") or "").endswith("/issues/700")]
            self.assertTrue(any(a.get("agent") == "Antigravity"
                                for lk in links for a in lk.get("assignees") or ()),
                            "the accepted changed plan did not permit the ASSIGN")

        run(go())


class PlanDeliveryTests(PlanCase):
    def test_down_home_coordinator_standin_answers_the_plan(self):
        self.make_channel("Hermes")
        self.make_channel("Codex")
        self.make_channel("Reasonix")
        self.make_channel("Antigravity")

        async def go():
            store = await self.seed(approvals=[(REPO, 801)], lease_alias="Codex")
            # Mark the home coordinator down; the holder records a stand-in.
            for alias in ("Codex", "Reasonix", "Antigravity"):
                self.presence(alias, up=("Codex", "Reasonix", "Antigravity"),
                              down=("Hermes",))
            self.presence("Hermes", up=("Codex", "Reasonix", "Antigravity"),
                          down=("Hermes",))
            await self.beat("Codex", now=self.clock() + 1)
            standin = self.channels["Codex"].routing_coordinator(GROUP, HOME)
            self.assertTrue(standin and standin != "Hermes",
                            f"no stand-in was chosen: {standin!r}")
            self.assertIsInstance(store.read(K.topic_standin(HOME)), dict)
            # The stand-in answers PLAN OK to the topic's plan.
            plan_text = "PLAN: #801\n#801 @Antigravity as developer effort high"
            if standin == "Codex":
                # Same bot as the topic coordinator: both turns consume scripted replies.
                self.adapters["Codex"].replies = [plan_text, "PLAN OK: #801"]
                await self.channels["Codex"].handle_event(
                    self.admin("coordinator, update", thread_id=TOPIC, message_id=10))
                await self.drain(self.channels["Codex"])
                await self.beat("Codex", now=self.clock() + 2)
            else:
                await self.send_lines("Codex", plan_text, thread_id=TOPIC,
                                      message_id=10)
                self.adapters[standin].replies = ["PLAN OK: #801"]
                await self.beat(standin, now=self.clock() + 2)
            plan = store.read(plan_key(REPO, 801)) or {}
            self.assertEqual(plan.get("status"), "accepted", plan)

        run(go())

    def test_plan_without_an_answer_for_ten_minutes_starts_only_placed_items(self):
        self.make_channel("Hermes")
        self.make_channel("Codex")
        self.make_channel("Antigravity")

        async def go():
            store = await self.seed(
                approvals=[(REPO, 901), (REPO, 902)],
                links={TOPIC: [self.make_link(901, placement="route")]})
            await self.send_lines(
                "Codex",
                "PLAN: #901\n"
                "#901 @Antigravity as developer effort high\n"
                "#902 @Antigravity as developer effort high",
                thread_id=TOPIC, message_id=10)
            self.adapters["Hermes"].replies = []      # no answer
            await self.beat("Hermes", now=self.clock() + 1)
            self.assertEqual((store.read(plan_key(REPO, 901)) or {}).get("status"),
                             "pending_home")
            await self.beat("Codex", now=self.clock() + 601)
            plan = store.read(plan_key(REPO, 901)) or {}
            self.assertEqual(plan.get("status"), "timeout", plan)
            self.assertEqual(self.work_links(store, 902), [],
                             "a timed-out plan placed an unplaced item")
            edits = "\n".join(str(e.get("text") or "")
                              for e in self.channels["Codex"].bot.edits)
            self.assertIn("no answer from home in 10 minutes", edits.lower())
            self.assertIn("only items home already placed", edits.lower())
            # #901 was already placed by ROUTE and starts; #902 stays unplaced.
            self.assertTrue(await self.dev_start(901, thread_id=TOPIC),
                            "an already placed item did not start after plan timeout")
            self.assertFalse(await self.dev_start(902, thread_id=TOPIC),
                             "an unplaced item started after plan timeout")

        run(go())

    def test_late_home_answer_changes_only_items_that_have_not_started(self):
        self.make_channel("Hermes")
        self.make_channel("Codex")
        self.make_channel("Antigravity")

        async def go():
            store = await self.seed(
                approvals=[(REPO, 1001), (REPO, 1002)],
                links={TOPIC: [self.make_link(1001, placement="route")]},
                builds=[(REPO, 1001, TOPIC)])
            await self.send_lines(
                "Codex",
                "PLAN: #1001\n"
                "#1001 @Codex as developer effort high\n"
                "#1002 @Antigravity as developer effort low",
                thread_id=TOPIC, message_id=10)
            self.adapters["Hermes"].replies = []
            await self.beat("Hermes", now=self.clock() + 1)
            await self.beat("Codex", now=self.clock() + 601)
            self.assertEqual((store.read(plan_key(REPO, 1001)) or {}).get("status"),
                             "timeout")
            # Home answers late with a changed plan in a later home turn.
            await self.send_lines(
                "Hermes",
                "PLAN: #1001\n"
                "#1001 @Antigravity as developer effort high\n"
                "#1002 @Codex as developer effort high\n"
                "REASON: late change",
                thread_id=HOME, message_id=30)
            await self.beat("Codex", now=self.clock() + 603)
            plan = store.read(plan_key(REPO, 1001)) or {}
            self.assertEqual(plan.get("status"), "accepted", plan)
            self.assertTrue(plan.get("late"))
            # #1001 had started: its placement and build record were not changed.
            started = self.work_links(store, 1001)[0]
            self.assertEqual(started.get("placement"), "route")
            self.assertEqual((store.read(K.build(REPO, 1001)) or {}).get("agent"),
                             "Codex")
            # #1002 had not started: it was placed by the late accepted plan.
            unstarted = self.work_links(store, 1002)
            self.assertEqual(len(unstarted), 1, unstarted)
            self.assertEqual(unstarted[0].get("placement"), "plan")

        run(go())

    def test_admin_plan_lines_override_both_and_need_no_home_turn(self):
        self.make_channel("Hermes")
        self.make_channel("Codex")
        self.make_channel("Antigravity")

        async def go():
            store = await self.seed(approvals=[(REPO, 1201)], lease_alias="Codex")
            await self.channels["Codex"].handle_event(self.admin(
                "PLAN: #1201\n#1201 @Antigravity as developer effort high",
                thread_id=TOPIC, message_id=50))
            await self.drain(self.channels["Codex"])
            plan = store.read(plan_key(REPO, 1201)) or {}
            self.assertEqual(plan.get("status"), "accepted", plan)
            self.assertTrue(plan.get("accepted_items"))
            links = self.work_links(store, 1201)
            self.assertEqual(len(links), 1, links)
            self.assertEqual(links[0].get("placement"), "plan")
            self.assertEqual(self.adapters["Hermes"].seen, [],
                             "an admin plan still asked home")

        run(go())

    def test_home_coordination_off_keeps_the_old_plan_and_link_behaviour(self):
        self.make_channel("Hermes")
        self.make_channel("Codex")
        self.make_channel("Antigravity")

        async def go():
            store = await self.seed(approvals=[(REPO, 1101)],
                                    home_coordination=False)
            await self.send_lines("Codex", "LINK: #1101 as work",
                                  thread_id=TOPIC, message_id=10)
            await self.channels["Hermes"].state_link.process_requests()
            await self.drain(self.channels["Hermes"])
            links = self.work_links(store, 1101)
            self.assertEqual(len(links), 1, links)
            self.assertTrue(await self.dev_start(1101, thread_id=TOPIC),
                            "with home_coordination off a developer did not start")
            await self.send_lines(
                "Codex",
                "PLAN: #1101\n#1101 @Antigravity as developer effort high",
                thread_id=TOPIC, message_id=11)
            self.assertIsNone(store.read(plan_key(REPO, 1101)),
                              "a plan was recorded with home_coordination off")
            self.assertEqual(self.plan_post_count("Codex"), 0)

        run(go())



if __name__ == "__main__":
    unittest.main()
