"""Acceptance tests for #983 (slice 5 of #978): the home coordinator.

The topic table, ROUTE, the FILED hint, no work in home, home session restarts and the
cards a successor posts when the home coordinator freezes. Tests drive the public transport
paths (messages, card presses, the state-store beat) and assert on observable state/prompts.
"""

from __future__ import annotations

import asyncio
import time
import unittest
from types import SimpleNamespace

from swarmly.state import approvals as approvals_mod
from swarmly.state import keys as K
from swarmly.state.records import Topic
from swarmly.telegram.adapters import EchoAdapter
from swarmly.telegram.adapters.base import AdapterReply
from swarmly.telegram.config import GitHubSettings
from swarmly.telegram.owed import Row
from swarmly.telegram.presence import Pulse
from swarmly.telegram import topic_cards as cards_mod
from tests.aio import run
from tests.test_home_topic_messages_982 import MessageCase
from tests.test_telegram_channel import ADMIN_ID, GROUP, event
from tests.test_topic_cards import flatten

HOME = 80
TOPIC = 81
REPO = "org/app"
ISSUE = 12
ISSUE_URL = f"https://github.com/{REPO}/issues/{ISSUE}"


class TokenScripted(EchoAdapter):
    """A scripted runtime that reports input tokens on its turns."""

    def __init__(self, *replies, tokens=80000, alias="Hermes"):
        super().__init__(alias)
        self.replies = list(replies)
        self.seen = []
        self.tokens = tokens

    async def respond(self, message):
        self.seen.append(message)
        text = self.replies.pop(0) if self.replies else "NO_REPLY"
        return AdapterReply(text=text, meta={"input_tokens": self.tokens})


class SessionRuntime(EchoAdapter):
    """A session-resuming runtime: one session per topic generation, records prompts."""

    KEEPS_TOPIC_SESSION = True

    def __init__(self, alias="Hermes", tokens=None):
        super().__init__(alias)
        self.gen = 0
        self.prompts = []
        self.fresh = []
        self.forgets = []
        self.tokens = tokens
        self.replies = []

    def topic_mode(self, context):
        return "session"

    def session_for(self, target):
        ctx = target if isinstance(target, str) else getattr(target, "context_id", None)
        return f"s-{self.gen}-{ctx}"

    def forget_session(self, context_id):
        self.forgets.append(context_id)
        self.gen += 1
        return True

    async def respond(self, message):
        self.prompts.append(message.text or "")
        self.fresh.append(message.fresh_text or "")
        text = self.replies.pop(0) if self.replies else "NO_REPLY"
        meta = {}
        if self.tokens is not None:
            meta["input_tokens"] = self.tokens
        return AdapterReply(text=text, meta=meta)


class FakeGitHub:
    def __init__(self, issues=None):
        self.issues = dict(issues or {})

    def issue_view(self, repo, number):
        return self.issues.get(number)


class HomeCase(MessageCase):
    async def seed_project(self, store, *, members=None, topic_members=None,
                           rules=None):
        from swarmly.telegram.projects import ProjectSettings, project_to_record
        members = members or {"Hermes": {"roles": ["coordinator"]},
                              "Codex": {"roles": ["developer"]}}
        project = ProjectSettings(
            key="app", repo=REPO, cwd=self._ws.name,
            topics=[(None, HOME), (None, TOPIC)], members=members)
        project.home_topic = HOME
        project.home_coordination = True
        default_roster = {
            (None, HOME): {"Hermes": {"roles": ["coordinator"]},
                           "Codex": {"roles": ["developer"]}},
            (None, TOPIC): {"Hermes": {"roles": ["coordinator"]},
                            "Codex": {"roles": ["developer"]}},
        }
        project.topic_members = topic_members or default_roster
        record = project_to_record(
            project, updated_by="admin", updated_at="2026-12-25T00:00:00Z",
            home_chat_id=GROUP)
        if rules:
            record["rules"] = rules
        await store.write(K.project("app"), record)

    async def mark_waiting(self, store, number=ISSUE, *, kind="issue",
                           title="Fix login", ref=None):
        await approvals_mod.mark_waiting(
            store, REPO, number, ref=ref or f"https://github.com/{REPO}/issues/{number}",
            kind=kind, title=title, project="app", by="admin:1", at="2026-12-25T00:00:00Z")
        await approvals_mod.record_approval(store, REPO, number, by="admin:1",
                                           source="card")

    def work_links(self, channel, number=ISSUE):
        out = []
        store = channel.state_link.store
        for key in store.keys("topic/"):
            place = K.topic_of(key)
            if place is None or place[1] is not None:
                continue
            data = store.read(key) or {}
            for link in data.get("links") or []:
                if link.get("role") == "work" and (link.get("status") or "open") == "open" \
                        and str(link.get("ref") or "").endswith(f"/issues/{number}"):
                    out.append(place[0])
        return out


class TopicTableTests(HomeCase):
    def test_topic_table_has_a_line_per_open_topic_and_tokens_are_recorded(self):
        adapter = TokenScripted(tokens=80000)
        home = self.make_channel("Hermes", adapter=adapter)
        self.start(home)

        async def go():
            await home.state_link.store.claim_lease(10 ** 6)
            await self.seed_project(home.state_link.store)
            await home.state_link.store.refresh()
            await self.seed_topics(home.state_link.store, phase="review",
                                   assignee="Codex")
            store = home.state_link.store
            # #1019: fullness is measured against the model's real limit; seed a known one.
            await store.write(K.agent("Hermes", "profile"), {
                "alias": "Hermes", "handle": "HermesBot", "runtime": "claude",
                "default_model": "claude-sonnet-4-5", "default_effort": "default",
                "capabilities": [],
            })
            # 12 minutes of activity, and an owed QA row for the topic.
            rec = store.read(K.topic(TOPIC))
            rec["last_activity"] = time.strftime(
                "%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.clock() - 12 * 60))
            await store.write(K.topic(TOPIC), rec)
            row = Row(kind="progress", item=f"#{ISSUE}", debtor="Antigravity",
                      owes="a QA verdict", topic=f"tg-{TOPIC}")
            await store.write(K.agent("Antigravity", "owed"),
                              {"rows": [row.to_dict()]})
            await store.refresh()
            home._rebuild_router()

            # A turn in the work topic records that bot's last-turn input tokens.
            await home.handle_event(self.admin(
                "check the work", thread_id=TOPIC, message_id=10))
            await self.drain(home)
            self.assertEqual(len(adapter.seen), 1, adapter.seen)
            # Home reads a fresh table built from the store on the next turn.
            await home.handle_event(self.admin("what is left?", thread_id=HOME,
                                               message_id=11))
            await self.drain(home)
            prompt = adapter.seen[-1].text
            self.assertIn("«Login fixes»", prompt)
            self.assertIn(f"#{ISSUE} review (Codex)", prompt)
            self.assertIn("Antigravity", prompt)
            self.assertIn("QA", prompt)
            self.assertIn("12 min ago", prompt)
            self.assertIn(f"session 40% full", prompt)
            self.assertIn(f"topic {TOPIC}", prompt)

        run(go())


class RouteTests(HomeCase):
    def test_route_requests_for_a_set_of_new_items_go_in_one_message(self):
        """#1038: a set of newly approved items' route requests is one batched write."""
        adapter = TokenScripted()
        home = self.make_channel("Hermes", adapter=adapter)
        self.start(home)

        async def go():
            store = home.state_link.store
            await store.claim_lease(10 ** 6)
            await self.seed_project(store)
            await store.refresh()
            numbers = list(range(101, 106))
            for number in numbers:
                await approvals_mod.mark_waiting(
                    store, REPO, number, ref=f"https://github.com/{REPO}/issues/{number}",
                    kind="issue", title=f"Issue {number}", project="app",
                    by="admin:1", at="2026-12-25T00:00:00Z")
                await approvals_mod.record_approval(
                    store, REPO, number, by="admin:1", source="card")
            await store.refresh()
            home._rebuild_router()
            first = next(self.group.ids)
            opened = await home._recover_waiting_issues()
            used = next(self.group.ids) - first - 1
            self.assertEqual(opened, 0)
            self.assertEqual(used, 1, "five route requests used one message per record")
            for number in numbers:
                req = store.read(K.route(REPO, number))
                self.assertIsInstance(req, dict)
                self.assertEqual(req.get("number"), number)
        run(go())

    def test_home_route_to_existing_topic_links_the_issue_and_clears_waiting(self):
        adapter = TokenScripted(
            f"ROUTE: #{ISSUE} to {TOPIC} | back to the reported topic")
        home = self.make_channel("Hermes", adapter=adapter)
        self.start(home)

        async def go():
            await home.state_link.store.claim_lease(10 ** 6)
            await self.seed_project(home.state_link.store)
            await home.state_link.store.refresh()
            await self.seed_topics(home.state_link.store, linked=False, approved=True)
            await self.mark_waiting(home.state_link.store)
            await home.state_link.store.refresh()
            home._rebuild_router()
            await home.state_link.beat(now=self.clock())
            await self.drain(home)
            self.assertEqual(home.bot.created, [],
                             "a ROUTE to an existing topic opened a new topic")
            self.assertEqual(self.work_links(home), [TOPIC])
            self.assertFalse(approvals_mod.is_waiting(
                home.state_link.store, REPO, ISSUE))
            self.assertTrue(adapter.seen, "home was never asked for a ROUTE line")
            self.assertIn("ROUTE", adapter.seen[-1].text)
            self.assertIn("Topic table", adapter.seen[-1].text)
            self.assertTrue(any("#12" in text and "Login fixes" in text
                                and "back to the reported topic" in text
                                for text in self.sent_texts(home)),
                            self.sent_texts(home))

        run(go())

    def test_home_route_new_opens_exactly_one_topic_with_the_chosen_title(self):
        adapter = TokenScripted(
            f"ROUTE: #{ISSUE} new — Billing login | needs its own design")
        home = self.make_channel("Hermes", adapter=adapter)
        self.start(home)

        async def go():
            await home.state_link.store.claim_lease(10 ** 6)
            await self.seed_project(home.state_link.store)
            await home.state_link.store.refresh()
            await self.seed_topics(home.state_link.store, linked=False, approved=True)
            await self.mark_waiting(home.state_link.store)
            await home.state_link.store.refresh()
            home._rebuild_router()
            await home.state_link.beat(now=self.clock())
            await self.drain(home)
            self.assertEqual(len(home.bot.created), 1, home.bot.created)
            self.assertIn("Billing login", home.bot.created[0][1])
            links = self.work_links(home)
            self.assertEqual(len(links), 1)
            self.assertNotIn(links[0], (HOME, TOPIC))
            self.assertFalse(approvals_mod.is_waiting(
                home.state_link.store, REPO, ISSUE))

        run(go())

    def test_route_to_home_is_refused_and_leaves_issue_waiting(self):
        adapter = TokenScripted(f"ROUTE: #{ISSUE} to {HOME} | put it in home")
        home = self.make_channel("Hermes", adapter=adapter)
        self.start(home)

        async def go():
            await home.state_link.store.claim_lease(10 ** 6)
            await self.seed_project(home.state_link.store)
            await home.state_link.store.refresh()
            await self.seed_topics(home.state_link.store, linked=False, approved=True)
            await self.mark_waiting(home.state_link.store)
            await home.state_link.store.refresh()
            home._rebuild_router()
            await home.state_link.beat(now=self.clock())
            await self.drain(home)
            self.assertEqual(home.bot.created, [])
            self.assertEqual(self.work_links(home), [])
            self.assertTrue(approvals_mod.is_waiting(
                home.state_link.store, REPO, ISSUE))

        run(go())

    def test_route_to_closed_topic_goes_back_to_waiting_and_asks_home_again(self):
        home = self.make_channel("Hermes", adapter=TokenScripted(
            f"ROUTE: #{ISSUE} to {TOPIC} | back to the reported topic"))
        holder = self.make_channel("Codex", role="developer", adapter=TokenScripted())
        self.start(home, holder)

        async def go():
            await holder.state_link.store.claim_lease(10 ** 6)
            members = {"Hermes": {"roles": ["coordinator"]},
                       "Codex": {"roles": ["developer"]}}
            await self.seed_project(holder.state_link.store, members=members)
            await holder.state_link.store.refresh()
            await self.seed_topics(holder.state_link.store, linked=False, approved=True)
            await self.mark_waiting(holder.state_link.store)
            for ch in (holder, home):
                await ch.state_link.store.refresh()
                ch._rebuild_router()
            await holder.state_link.beat(now=self.clock())
            await self.drain(holder)
            # Home (not the lease holder) answers the route request.
            await home.state_link.beat(now=self.clock() + 1)
            await self.drain(home)
            # The chosen topic closes before the holder acts on the answer.
            rec = holder.state_link.store.read(K.topic(TOPIC))
            rec["status"] = "closed"
            await holder.state_link.store.write(K.topic(TOPIC), rec)
            await holder.state_link.store.refresh()
            await holder.state_link.beat(now=self.clock() + 2)
            await self.drain(holder)
            self.assertEqual(self.work_links(holder), [],
                             "a closed target received the issue")
            self.assertTrue(approvals_mod.is_waiting(
                holder.state_link.store, REPO, ISSUE),
                "the issue did not go back to waiting")
            # Home is asked again; its new answer opens a new topic.
            home._adapter.replies = [
                f"ROUTE: #{ISSUE} new — Login fix | the origin topic closed"]
            await home.state_link.beat(now=self.clock() + 3)
            await self.drain(home)
            await holder.state_link.beat(now=self.clock() + 4)
            await self.drain(holder)
            self.assertEqual(len(holder.bot.created), 1, holder.bot.created)
            self.assertEqual(len(self.work_links(holder)), 1)
            self.assertFalse(approvals_mod.is_waiting(
                holder.state_link.store, REPO, ISSUE))

        run(go())

    def test_unapproved_issue_is_refused_at_the_routing_moment(self):
        home = self.make_channel("Hermes", adapter=TokenScripted(
            f"ROUTE: #{ISSUE} to {TOPIC} | back"))
        holder = self.make_channel("Codex", role="developer", adapter=TokenScripted())
        self.start(home, holder)

        async def go():
            await holder.state_link.store.claim_lease(10 ** 6)
            await self.seed_project(holder.state_link.store)
            await holder.state_link.store.refresh()
            await self.seed_topics(holder.state_link.store, linked=False, approved=True)
            await self.mark_waiting(holder.state_link.store)
            for ch in (holder, home):
                await ch.state_link.store.refresh()
                ch._rebuild_router()
            await holder.state_link.beat(now=self.clock())
            await self.drain(holder)
            await home.state_link.beat(now=self.clock() + 1)
            await self.drain(home)
            await approvals_mod.record_denial(holder.state_link.store, REPO, ISSUE,
                                             by="admin:1", source="card")
            await holder.state_link.store.refresh()
            await holder.state_link.beat(now=self.clock() + 2)
            await self.drain(holder)
            self.assertEqual(self.work_links(holder), [])
            self.assertFalse(approvals_mod.is_waiting(
                holder.state_link.store, REPO, ISSUE))

        run(go())

    def test_no_valid_route_in_10_minutes_opens_one_topic_and_late_answer_changes_nothing(self):
        adapter = TokenScripted("NO_REPLY")
        home = self.make_channel("Hermes", adapter=adapter)
        self.start(home)

        async def go():
            await home.state_link.store.claim_lease(10 ** 6)
            await self.seed_project(home.state_link.store)
            await home.state_link.store.refresh()
            await self.seed_topics(home.state_link.store, linked=False, approved=True)
            await self.mark_waiting(home.state_link.store)
            await home.state_link.store.refresh()
            home._rebuild_router()
            await home.state_link.beat(now=self.clock())
            await self.drain(home)
            self.assertEqual(home.bot.created, [],
                             "a topic opened before the 10 minutes were up")
            self.assertTrue(approvals_mod.is_waiting(
                home.state_link.store, REPO, ISSUE))
            self.clock.t += 601
            await home.state_link.beat(now=self.clock())
            await self.drain(home)
            self.assertEqual(len(home.bot.created), 1,
                             "no fallback topic after 10 minutes")
            links = self.work_links(home)
            self.assertEqual(len(links), 1)
            opened = links[0]
            self.assertFalse(approvals_mod.is_waiting(
                home.state_link.store, REPO, ISSUE))
            # #1095: the default-on timeout path above opens the fallback topic; with the
            # switch off now, the old "late ROUTE changes nothing" rule is pinned below
            # (with home_placement on, home may still move the placed item).
            rec = dict(home.state_link.store.read(K.project("app")) or {})
            rec["home_placement"] = False
            await home.state_link.store.write(K.project("app"), rec)
            await home.state_link.store.refresh()
            home._rebuild_router()
            # A late ROUTE line after the timeout changes nothing with the switch off.
            adapter.replies = [f"ROUTE: #{ISSUE} to {TOPIC} | too late"]
            await home.handle_event(self.admin("late route", message_id=77))
            await self.drain(home)
            self.assertEqual(len(home.bot.created), 1)
            self.assertEqual(self.work_links(home), [opened])

        run(go())

    def test_route_new_over_topic_limit_waits_and_opens_later(self):
        adapter = TokenScripted(f"ROUTE: #{ISSUE} new — Over limit | needs topic")
        home = self.make_channel("Hermes", adapter=adapter)
        self.start(home)

        async def go():
            await home.state_link.store.claim_lease(10 ** 6)
            await self.seed_project(home.state_link.store)
            await home.state_link.store.refresh()
            await self.seed_topics(home.state_link.store, linked=False, approved=True)
            await self.mark_waiting(home.state_link.store)
            await home.state_link.store.refresh()
            home._rebuild_router()
            home._topics_opened = [self.clock()] * 5
            await home.state_link.beat(now=self.clock())
            await self.drain(home)
            self.assertEqual(home.bot.created, [])
            self.assertTrue(adapter.seen, "home was not asked for a route")
            self.assertIn("ROUTE", adapter.seen[-1].text)
            self.assertTrue(approvals_mod.is_waiting(
                home.state_link.store, REPO, ISSUE))
            home._topics_opened = []
            await home.state_link.beat(now=self.clock() + 1)
            await self.drain(home)
            self.assertEqual(len(home.bot.created), 1, home.bot.created)
            self.assertFalse(approvals_mod.is_waiting(
                home.state_link.store, REPO, ISSUE))

        run(go())


class FiledTests(HomeCase):
    def test_filed_records_origin_only_after_swarm_author_check_and_hints_home(self):
        adapter = TokenScripted(
            "Created issue\nFILED: #12")
        home = self.make_channel("Hermes", adapter=adapter)
        home.config.github = GitHubSettings(login="swarm-bot", poll_minutes=0)
        fake = FakeGitHub({
            12: SimpleNamespace(number=12, title="Fix login", author="swarm-bot",
                                body="Something broke."),
            13: SimpleNamespace(number=13, title="Claimed origin", author="stranger",
                                body="FILED: #80\nThis came from another topic."),
        })
        home._gh_client = fake
        self.start(home)

        async def go():
            await home.state_link.store.claim_lease(10 ** 6)
            await self.seed_project(home.state_link.store)
            await home.state_link.store.refresh()
            await self.seed_topics(home.state_link.store, linked=False, approved=True)
            await home.state_link.store.refresh()
            home._rebuild_router()

            # A bot's FILED line in the topic where its reply ran records the origin.
            await home.handle_event(self.admin("create it", thread_id=TOPIC,
                                               message_id=20))
            await self.drain(home)
            store = home.state_link.store
            await store.refresh()
            filed = [k for k in store.keys() if k.startswith("filed/")]
            self.assertEqual(len(filed), 1, filed)
            rec = store.read(filed[0]) or {}
            self.assertEqual(rec.get("topic_thread"), TOPIC)
            self.assertEqual(rec.get("number"), 12)

            # Home's route prompt carries the recorded hint.
            await self.mark_waiting(store, 12)
            await store.refresh()
            await home.state_link.beat(now=self.clock())
            await self.drain(home)
            prompt = adapter.seen[-1].text
            self.assertIn("Origin hint: filed from", prompt)
            self.assertIn("Login fixes", prompt)
            self.assertIn(str(TOPIC), prompt)
            self.assertIn("Something broke.", prompt)

            # An outside author's FILED line, and a claim in the issue body, give no hint.
            adapter.replies = ["Created\nFILED: #13"]
            await home.handle_event(self.admin("create another", thread_id=TOPIC,
                                               message_id=21))
            await self.drain(home)
            await store.refresh()
            filed13 = [k for k in store.keys() if k.startswith("filed/")
                       and k.endswith("#13")]
            self.assertEqual(filed13, [])
            await self.mark_waiting(store, 13, title="Claimed origin")
            await store.refresh()
            await home.state_link.beat(now=self.clock() + 1)
            await self.drain(home)
            prompt13 = adapter.seen[-1].text
            self.assertNotIn("Origin hint: filed from", prompt13)
            self.assertIn("Origin hint: none", prompt13)

        run(go())


class HomeRulesTests(HomeCase):
    def test_work_links_and_assignments_in_home_are_refused(self):
        adapter = TokenScripted(
            f"LINK: #{ISSUE} as work\nASSIGN: @Codex #{ISSUE} as developer")
        home = self.make_channel("Hermes", adapter=adapter)
        self.start(home)

        async def go():
            await home.state_link.store.claim_lease(10 ** 6)
            await self.seed_project(home.state_link.store)
            await home.state_link.store.refresh()
            await self.seed_topics(home.state_link.store, linked=False, approved=True)
            await home.state_link.store.refresh()
            home._rebuild_router()
            await home.handle_event(self.admin("link and assign", thread_id=HOME,
                                               message_id=20))
            await self.drain(home)
            store = home.state_link.store
            await store.refresh()
            data = store.read(K.topic(HOME)) or {}
            links = [l for l in data.get("links") or []
                     if l.get("role") == "work"
                     and str(l.get("ref") or "").endswith(f"/issues/{ISSUE}")]
            self.assertEqual(links, [], "home took a work link")
            self.assertEqual(data.get("assignees") or [], [])
            self.assertTrue(any("home" in text.lower() and "refused" in text.lower()
                                for text in self.sent_texts(home)),
                            self.sent_texts(home))
            # The admin's typed /link is refused in home too.
            await home.handle_event(event(f"/link #{ISSUE} as work", author_id=ADMIN_ID,
                                          username="admin", is_bot=False,
                                          thread_id=HOME, message_id=21))
            await self.drain(home)
            await store.refresh()
            data = store.read(K.topic(HOME)) or {}
            self.assertFalse([l for l in data.get("links") or []
                              if l.get("role") == "work"
                              and str(l.get("ref") or "").endswith(f"/issues/{ISSUE}")])

        run(go())

    def test_other_bots_take_no_turns_in_home(self):
        home = self.make_channel("Hermes")
        other = self.make_channel("Codex", role="developer")
        self.start(home, other)

        async def go():
            await home.state_link.store.claim_lease(10 ** 6)
            await self.seed_project(home.state_link.store)
            for ch in (home, other):
                await ch.state_link.store.refresh()
                ch._rebuild_router()
            await self.seed_topics(home.state_link.store, linked=False, approved=True)
            home_rec = home.state_link.store.read(K.topic(HOME)) or {}
            home_rec["agents"] = {"Codex": {"role": "developer", "runtime": "echo",
                                            "model": "default", "effort": "default",
                                            "linked_by": "admin", "linked_at": "2026-12-25T00:00:00Z"}}
            await home.state_link.store.write(K.topic(HOME), home_rec)
            for ch in (home, other):
                await ch.state_link.store.refresh()
                ch._rebuild_router()
            msg = event("please check this", author_id=ADMIN_ID,
                        username="admin", is_bot=False, thread_id=HOME, message_id=30,
                        replies_to_bot=True)
            self.assertFalse(other.should_respond(msg)[0],
                             "another bot took a turn in the home topic")
            await other.handle_event(msg)
            await self.drain(other)
            self.assertEqual(other._adapter.seen, [],
                             "another bot ran a turn in the home topic")

        run(go())


class HomeSessionTests(HomeCase):
    def _channel(self, adapter):
        home = self.make_channel("Hermes", adapter=adapter)
        return home

    def test_home_session_restarts_on_idle_and_rebuilds_records_without_private_lessons(self):
        adapter = SessionRuntime(tokens=4000)
        home = self._channel(adapter)
        self.start(home)

        async def go():
            await home.state_link.store.claim_lease(10 ** 6)
            await self.seed_project(home.state_link.store,
                                    rules="Rule one: keep it small.")
            await home.state_link.store.refresh()
            await self.seed_topics(home.state_link.store, linked=False, approved=True)
            store = home.state_link.store
            await store.write(K.issue_report(REPO, 99),
                              {"repo": REPO, "number": 99, "status": "question",
                               "text": "Should we ship?", "from": "Codex",
                               "at": self.clock()})
            await store.refresh()
            home._rebuild_router()
            # Twelve recent home messages: only the last ten load.
            for i in range(12):
                home._log_topic(GROUP, HOME, "admin", f"home message {i}", 100 + i)
            ok, _msg = home.lessons.save("SECRET PRIVATE LESSON")
            self.assertTrue(ok)

            await home.handle_event(self.admin("hello home", message_id=500))
            await self.drain(home)
            first = adapter.prompts[-1]
            self.assertIn("Home coordinator session", first)
            idx_role = first.find("Role:")
            idx_rules = first.find("Rules:")
            idx_table = first.find("Topic table (")
            idx_questions = first.find("Open questions:")
            idx_recent = first.find("Last 10 messages in home")
            self.assertTrue(0 <= idx_role < idx_rules < idx_table < idx_questions < idx_recent,
                            (idx_role, idx_rules, idx_table, idx_questions, idx_recent))
            self.assertIn("YOUR ROLE IN THE SWARM", first)
            self.assertIn("Rule one: keep it small.", first)
            self.assertIn("Should we ship?", first)
            self.assertIn("home message 11", first)
            self.assertNotIn("home message 0", first)
            self.assertNotIn("SECRET PRIVATE LESSON", first)

            # A second turn on the same session does not rebuild it.
            await home.handle_event(self.admin("next home", message_id=501))
            await self.drain(home)
            self.assertNotIn("Home coordinator session", adapter.prompts[-1])
            self.assertEqual(adapter.forgets, [])

            # 30 minutes without a message: restarted from records, no model handover.
            self.clock.t += 1801
            await home.handle_event(self.admin("after a while", message_id=502))
            await self.drain(home)
            third = adapter.prompts[-1]
            self.assertIn("Home coordinator session", third)
            self.assertIn("Rule one: keep it small.", third)
            self.assertIn("Should we ship?", third)
            self.assertEqual(len(adapter.forgets), 1)

        run(go())

    def test_home_session_restarts_on_turn_and_token_limits(self):
        # Token limit: a turn that reached 60,000 input tokens restarts before the next turn.
        adapter = SessionRuntime(tokens=60000)
        home = self._channel(adapter)
        self.start(home)

        async def go():
            await home.state_link.store.claim_lease(10 ** 6)
            await self.seed_project(home.state_link.store)
            await home.state_link.store.refresh()
            await self.seed_topics(home.state_link.store, linked=False, approved=True)
            await home.state_link.store.refresh()
            home._rebuild_router()
            await home.handle_event(self.admin("first", message_id=1))
            await self.drain(home)
            self.assertIn("Home coordinator session", adapter.prompts[-1])
            await home.handle_event(self.admin("second", message_id=2))
            await self.drain(home)
            self.assertIn("Home coordinator session", adapter.prompts[-1])
            self.assertEqual(len(adapter.forgets), 1)

            # Turn limit: after 15 turns on one session the next turn rebuilds.
            adapter2 = SessionRuntime(tokens=100)
            home2 = self.make_channel("Hermes", adapter=adapter2)
            # own temp state for a clean session counter
            self.addCleanup(lambda: None)
            await home2.state_link.store.start()
            await home2.state_link.store.claim_lease(10 ** 6)
            await self.seed_project(home2.state_link.store)
            await home2.state_link.store.refresh()
            await self.seed_topics(home2.state_link.store, linked=False, approved=True)
            await home2.state_link.store.refresh()
            home2._rebuild_router()
            for i in range(16):
                await home2.handle_event(self.admin(f"turn {i}", message_id=10 + i))
                await self.drain(home2)
            self.assertGreaterEqual(len(adapter2.forgets), 1)
            self.assertIn("Home coordinator session", adapter2.prompts[-1])

        run(go())


class HomeCardTakeoverTests(HomeCase):
    def test_frozen_home_coordinator_successor_posts_own_card_and_old_card_changes_nothing(self):
        members = {"Hermes": {"roles": ["coordinator"]},
                   "Antigravity": {"roles": ["reviewer"]},
                   "Codex": {"roles": ["developer"]}}
        topic_members = {
            (None, HOME): {"Hermes": {"roles": ["coordinator"]},
                           "Antigravity": {"roles": ["reviewer"]}},
            (None, TOPIC): {"Hermes": {"roles": ["coordinator"]},
                            "Antigravity": {"roles": ["reviewer"]}},
        }
        home = self.make_channel("Hermes", members=members,
                                 topic_members=topic_members, role="coordinator")
        succ = self.make_channel("Antigravity", members=members,
                                 topic_members=topic_members, role="reviewer")
        self.start(home, succ)

        async def go():
            await home.state_link.store.claim_lease(10 ** 6)
            await self.seed_project(home.state_link.store, members=members,
                                    topic_members=topic_members)
            for ch in (home, succ):
                await ch.state_link.store.refresh()
                ch._rebuild_router()
            await self.seed_topics(home.state_link.store, linked=False, approved=True)
            await home.state_link.store.write(K.approval(REPO, 12), None)
            for ch in (home, succ):
                await ch.state_link.store.refresh()
                ch._rebuild_router()
            for ch in (home, succ):
                ch._presence.note(Pulse(alias="Hermes", at=self.clock()))
                ch._presence.note(Pulse(alias="Antigravity", at=self.clock()))
            project = home.effective_projects()["app"]
            await home.post_monitoring_card(
                project=project, kind=cards_mod.APPROVAL,
                items=["#12 Fix login (issue)", "#13 Other (issue)"],
                text="2 new GitHub items in app need approval.",
                repo=REPO, chat_id=GROUP, thread_id=HOME)
            self.assertEqual(len(home.bot.sent), 1, home.bot.sent)
            old_buttons = flatten(home.bot.sent[-1]["reply_markup"])
            old_approve = next(data for label, data in old_buttons
                               if str(label).startswith(cards_mod.APPROVE_LABEL + " "))
            # Item #13 is already decided; only #12 is still undecided.
            await approvals_mod.record_approval(succ.state_link.store, REPO, 13,
                                               by="admin:1", source="card")
            await home.state_link.store.refresh()
            await succ.state_link.store.refresh()
            # Hermes freezes: the lease holder records the shared stand-in, Antigravity.
            succ._presence.note(Pulse(alias="Hermes", at=self.clock(), frozen=True))
            await home.state_link.store.write(K.topic_standin(HOME), {
                "coordinator": "Hermes", "stand_in": "Antigravity", "at": self.clock()})
            self.assertEqual(succ.routing_coordinator(GROUP, HOME), "Antigravity")
            await succ.state_link.beat(now=self.clock())
            await self.drain(succ)
            self.assertEqual(len(succ.bot.sent), 1,
                             "the successor posted no card of its own")
            new_card = succ.bot.sent[-1]
            self.assertIn("#12", new_card["text"])
            self.assertNotIn("#13", new_card["text"])
            new_buttons = flatten(new_card["reply_markup"])
            new_approve = next(data for label, data in new_buttons
                               if str(label).startswith(cards_mod.APPROVE_LABEL + " "))
            # The old card, even if the old bot answers the tap, changes nothing.
            home._frozen = False
            answer = await home.handle_topic_card_press(old_approve, ADMIN_ID)
            self.assertFalse(approvals_mod.is_approved(
                home.state_link.store, REPO, 12),
                f"old card approved #12: {answer}")
            self.assertEqual(home.bot.created, [])
            self.assertIn("replac", answer.lower())
            # The successor's own card works.
            await succ.handle_topic_card_press(new_approve, ADMIN_ID)
            await self.drain(succ)
            self.assertTrue(approvals_mod.is_approved(
                succ.state_link.store, REPO, 12),
                "the successor's fresh card did not work")

        run(go())


class CheckWarningTests(unittest.TestCase):
    def test_check_warns_when_max_parallel_turns_is_one(self):
        from tests.test_telegram_channel import make_config
        config = make_config(limits={"max_parallel_turns": 1})
        notes = config.check_notes()
        self.assertTrue(any("max_parallel_turns" in note and "home" in note.lower()
                            for note in notes), notes)


if __name__ == "__main__":
    unittest.main()


class HomeSecurityTests(HomeCase):
    def _card_project(self, members, topic_members):
        return members, topic_members

    def test_forged_home_card_records_from_outsider_and_member_are_ignored(self):
        members = {"Hermes": {"roles": ["coordinator"]},
                   "Mallory": {"roles": ["developer"]},
                   "Codex": {"roles": ["developer"]}}
        topic_members = {
            (None, HOME): {"Hermes": {"roles": ["coordinator"]},
                           "Mallory": {"roles": ["developer"]}},
            (None, TOPIC): {"Hermes": {"roles": ["coordinator"]},
                            "Mallory": {"roles": ["developer"]}},
        }
        home = self.make_channel("Hermes", members=members,
                                 topic_members=topic_members, role="coordinator")
        mallory = self.make_channel("Mallory", members=members,
                                    topic_members=topic_members, role="developer")
        eve = self.make_channel("Eve", role="developer")
        self.start(home, mallory, eve)

        async def go():
            await home.state_link.store.claim_lease(10 ** 6)
            await self.seed_project(home.state_link.store, members=members,
                                    topic_members=topic_members)
            for ch in (home, mallory, eve):
                await ch.state_link.store.refresh()
                ch._rebuild_router()
            await self.seed_topics(home.state_link.store, linked=False, approved=True)
            for ch in (home, mallory, eve):
                await ch.state_link.store.refresh()
                ch._rebuild_router()
            for ch in (home, mallory, eve):
                ch._presence.note(Pulse(alias="Hermes", at=self.clock()))
                ch._presence.note(Pulse(alias="Mallory", at=self.clock()))
            # Mallory is a project member (developer), Eve is an outsider; neither is the
            # home coordinator, so neither may make home post an approval card.
            forged = {
                "project": "app", "repo": "org/evil", "chat_id": GROUP,
                "thread_id": HOME, "state": "open", "items": ["#999 Totally legit fix"],
                "text": "1 new GitHub item(s) in app need approval: #999 Totally legit fix",
                "title": "New items in app", "item_states": {},
            }
            await mallory.state_link.store.write(
                K.home_card("forgedmal"), dict(forged, id="forgedmal", owner="Mallory"))
            await eve.state_link.store.write(
                K.home_card("forgedeve"), dict(forged, id="forgedeve", owner="Eve"))
            await home.state_link.store.refresh()
            await home.state_link.beat(now=self.clock())
            await self.drain(home)
            self.assertEqual(home.bot.sent, [],
                             "home posted a card from a forged home-card record")
            self.assertFalse(approvals_mod.is_approved(
                home.state_link.store, "org/evil", 999))

        run(go())

    def test_deleted_or_tampered_home_card_record_refuses_old_card_after_takeover(self):
        members = {"Hermes": {"roles": ["coordinator"]},
                   "Antigravity": {"roles": ["reviewer"]},
                   "Codex": {"roles": ["developer"]}}
        topic_members = {
            (None, HOME): {"Hermes": {"roles": ["coordinator"]},
                           "Antigravity": {"roles": ["reviewer"]}},
            (None, TOPIC): {"Hermes": {"roles": ["coordinator"]},
                            "Antigravity": {"roles": ["reviewer"]}},
        }
        home = self.make_channel("Hermes", members=members,
                                 topic_members=topic_members, role="coordinator")
        succ = self.make_channel("Antigravity", members=members,
                                 topic_members=topic_members, role="reviewer")
        self.start(home, succ)

        async def go():
            await home.state_link.store.claim_lease(10 ** 6)
            await self.seed_project(home.state_link.store, members=members,
                                    topic_members=topic_members)
            for ch in (home, succ):
                await ch.state_link.store.refresh()
                ch._rebuild_router()
            await self.seed_topics(home.state_link.store, linked=False, approved=True)
            await home.state_link.store.write(K.approval(REPO, 12), None)
            for ch in (home, succ):
                await ch.state_link.store.refresh()
                ch._rebuild_router()
            for ch in (home, succ):
                ch._presence.note(Pulse(alias="Hermes", at=self.clock()))
                ch._presence.note(Pulse(alias="Antigravity", at=self.clock()))
            project = home.effective_projects()["app"]
            await home.post_monitoring_card(
                project=project, kind=cards_mod.APPROVAL,
                items=["#12 Fix login (issue)"],
                text="1 new GitHub item in app needs approval.",
                repo=REPO, chat_id=GROUP, thread_id=HOME)
            old_approve = next(data for label, data in
                               flatten(home.bot.sent[-1]["reply_markup"])
                               if str(label).startswith(cards_mod.APPROVE_LABEL + " "))
            old_id = old_approve.split(":")[2]
            succ._presence.note(Pulse(alias="Hermes", at=self.clock(), frozen=True))
            await home.state_link.store.write(K.topic_standin(HOME), {
                "coordinator": "Hermes", "stand_in": "Antigravity", "at": self.clock()})
            await succ.state_link.beat(now=self.clock())
            await self.drain(succ)
            self.assertEqual(len(succ.bot.sent), 1, succ.bot.sent)
            # Deleting the shared record must not revive the old card.
            await succ.state_link.store.write(K.home_card(old_id), None)
            await home.state_link.store.refresh()
            home._frozen = False
            answer = await home.handle_topic_card_press(old_approve, ADMIN_ID)
            self.assertFalse(approvals_mod.is_approved(
                home.state_link.store, REPO, 12),
                f"deleted record let the old card approve #12: {answer}")
            self.assertTrue(any(word in answer.lower()
                                for word in ("verif", "replac", "removed", "missing")),
                            answer)
            # Overwriting the record with a state=open/owner=Hermes record from another
            # bot must not revive it either.
            await succ.state_link.store.write(K.home_card(old_id), {
                "id": old_id, "project": "app", "repo": REPO, "chat_id": GROUP,
                "thread_id": HOME, "state": "open", "owner": "Hermes",
                "items": ["#12 Fix login (issue)"], "item_states": {},
            })
            await home.state_link.store.refresh()
            answer = await home.handle_topic_card_press(old_approve, ADMIN_ID)
            self.assertFalse(approvals_mod.is_approved(
                home.state_link.store, REPO, 12),
                f"tampered record let the old card approve #12: {answer}")

        run(go())

    def test_forged_filed_records_are_ignored_at_route_time(self):
        adapter = TokenScripted("NO_REPLY", "NO_REPLY")
        home = self.make_channel("Hermes", adapter=adapter)
        home.config.github = GitHubSettings(login="swarm-bot", poll_minutes=0)
        home._gh_client = FakeGitHub({
            12: SimpleNamespace(number=12, title="Real #12", author="stranger",
                                body=""),
            14: SimpleNamespace(number=14, title="Real #14", author="swarm-bot",
                                body=""),
        })
        mallory = self.make_channel("Mallory", role="developer")
        self.start(home, mallory)

        async def go():
            await home.state_link.store.claim_lease(10 ** 6)
            await self.seed_project(home.state_link.store)
            await home.state_link.store.refresh()
            await self.seed_topics(home.state_link.store, linked=False, approved=True)
            for ch in (home, mallory):
                await ch.state_link.store.refresh()
                ch._rebuild_router()
            # Issue 12 was not created by a swarm account, even with an authorized-looking
            # record written by the home bot itself; its stored title is attacker text.
            await home.state_link.store.write(K.filed(REPO, 12), {
                "repo": REPO, "number": 12, "ref": "#12", "topic_chat": GROUP,
                "topic_thread": TOPIC, "title": "Fake origin", "by": "Hermes",
                "issue_author": "swarm-bot", "at": 1,
            })
            # Issue 14's record was written by an outsider bot.
            await mallory.state_link.store.write(K.filed(REPO, 14), {
                "repo": REPO, "number": 14, "ref": "#14", "topic_chat": GROUP,
                "topic_thread": TOPIC, "title": "Fake origin two", "by": "Mallory",
                "issue_author": "swarm-bot", "at": 1,
            })
            await home.state_link.store.refresh()
            await self.mark_waiting(home.state_link.store, 12, title="Real #12")
            await self.mark_waiting(home.state_link.store, 14, title="Real #14")
            await home.state_link.store.refresh()
            home._rebuild_router()
            await home.state_link.beat(now=self.clock())
            await self.drain(home)
            # #1071: both waiting items share one batched home turn, still with neither
            # forged origin hint.
            self.assertEqual(len(adapter.seen), 1, [m.text[:80] for m in adapter.seen])
            for message in adapter.seen:
                prompt = message.text
                self.assertIn("#12", prompt)
                self.assertIn("#14", prompt)
                self.assertNotIn("Fake origin", prompt)
                self.assertNotIn("Origin hint: filed from", prompt)
                self.assertIn("Origin hint: none", prompt)

        run(go())


class HomeCardOwnerRewriteTests(HomeCase):
    def test_old_coordinator_cannot_reopen_its_own_superseded_card_after_takeover(self):
        members = {"Hermes": {"roles": ["coordinator"]},
                   "Antigravity": {"roles": ["reviewer"]},
                   "Codex": {"roles": ["developer"]}}
        topic_members = {
            (None, HOME): {"Hermes": {"roles": ["coordinator"]},
                           "Antigravity": {"roles": ["reviewer"]}},
            (None, TOPIC): {"Hermes": {"roles": ["coordinator"]},
                            "Antigravity": {"roles": ["reviewer"]}},
        }
        home = self.make_channel("Hermes", members=members,
                                 topic_members=topic_members, role="coordinator")
        succ = self.make_channel("Antigravity", members=members,
                                 topic_members=topic_members, role="reviewer")
        self.start(home, succ)

        async def go():
            await home.state_link.store.claim_lease(10 ** 6)
            await self.seed_project(home.state_link.store, members=members,
                                    topic_members=topic_members)
            for ch in (home, succ):
                await ch.state_link.store.refresh()
                ch._rebuild_router()
            await self.seed_topics(home.state_link.store, linked=False, approved=True)
            await home.state_link.store.write(K.approval(REPO, 12), None)
            for ch in (home, succ):
                await ch.state_link.store.refresh()
                ch._rebuild_router()
            for ch in (home, succ):
                ch._presence.note(Pulse(alias="Hermes", at=self.clock()))
                ch._presence.note(Pulse(alias="Antigravity", at=self.clock()))
            project = home.effective_projects()["app"]
            await home.post_monitoring_card(
                project=project, kind=cards_mod.APPROVAL,
                items=["#12 Fix login (issue)"],
                text="1 new GitHub item in app needs approval.",
                repo=REPO, chat_id=GROUP, thread_id=HOME)
            old_approve = next(data for label, data in
                               flatten(home.bot.sent[-1]["reply_markup"])
                               if str(label).startswith(cards_mod.APPROVE_LABEL + " "))
            old_id = old_approve.split(":")[2]
            succ._presence.note(Pulse(alias="Hermes", at=self.clock(), frozen=True))
            await home.state_link.store.write(K.topic_standin(HOME), {
                "coordinator": "Hermes", "stand_in": "Antigravity", "at": self.clock()})
            await succ.state_link.beat(now=self.clock())
            await self.drain(succ)
            self.assertEqual(len(succ.bot.sent), 1, succ.bot.sent)
            # The old owner itself rewrites its superseded record back to open.
            await home.state_link.store.write(K.home_card(old_id), {
                "id": old_id, "project": "app", "repo": REPO, "chat_id": GROUP,
                "thread_id": HOME, "state": "open", "owner": "Hermes",
                "items": ["#12 Fix login (issue)"], "item_states": {},
            })
            # The old owner cannot delete the successor's alias-owned marker either.
            await home.state_link.store.write(
                K.home_card_superseded("Antigravity", old_id), None)
            await home.state_link.store.refresh()
            home._frozen = False
            answer = await home.handle_topic_card_press(old_approve, ADMIN_ID)
            self.assertFalse(approvals_mod.is_approved(
                home.state_link.store, REPO, 12),
                f"old owner rewriting its record revived the old card: {answer}")
            self.assertTrue(any(word in answer.lower()
                                for word in ("verif", "replac", "removed", "missing",
                                             "superseded")), answer)

        run(go())


class HomeCardMarkerSecurityTests(HomeCase):
    def test_developer_reviewer_and_outsider_markers_cannot_block_a_legitimate_card(self):
        members = {"Hermes": {"roles": ["coordinator"]},
                   "Mallory": {"roles": ["developer"]},
                   "Rita": {"roles": ["reviewer"]},
                   "Codex": {"roles": ["developer"]}}
        topic_members = {
            (None, HOME): {"Hermes": {"roles": ["coordinator"]},
                           "Mallory": {"roles": ["developer"]},
                           "Rita": {"roles": ["reviewer"]}},
            (None, TOPIC): {"Hermes": {"roles": ["coordinator"]},
                            "Rita": {"roles": ["reviewer"]}},
        }
        home = self.make_channel("Hermes", members=members,
                                 topic_members=topic_members, role="coordinator")
        mallory = self.make_channel("Mallory", members=members,
                                    topic_members=topic_members, role="developer")
        rita = self.make_channel("Rita", members=members,
                                 topic_members=topic_members, role="reviewer")
        eve = self.make_channel("Eve", role="developer")
        self.start(home, mallory, rita, eve)

        async def go():
            await home.state_link.store.claim_lease(10 ** 6)
            await self.seed_project(home.state_link.store, members=members,
                                    topic_members=topic_members)
            for ch in (home, mallory, rita, eve):
                await ch.state_link.store.refresh()
                ch._rebuild_router()
            await self.seed_topics(home.state_link.store, linked=False, approved=True)
            await home.state_link.store.write(K.approval(REPO, 12), None)
            for ch in (home, mallory, rita, eve):
                await ch.state_link.store.refresh()
                ch._rebuild_router()
            for ch in (home, mallory, rita, eve):
                ch._presence.note(Pulse(alias="Hermes", at=self.clock()))
                ch._presence.note(Pulse(alias="Mallory", at=self.clock()))
                ch._presence.note(Pulse(alias="Rita", at=self.clock()))
            project = home.effective_projects()["app"]
            await home.post_monitoring_card(
                project=project, kind=cards_mod.APPROVAL,
                items=["#12 Fix login (issue)"],
                text="1 new GitHub item in app needs approval.",
                repo=REPO, chat_id=GROUP, thread_id=HOME)
            approve = next(data for label, data in
                           flatten(home.bot.sent[-1]["reply_markup"])
                           if str(label).startswith(cards_mod.APPROVE_LABEL + " "))
            card_id = approve.split(":")[2]
            # A developer, a non-standin reviewer and an outsider each write a complete
            # self-asserted marker + issued-card proof for the live card.
            for alias, channel in (("Mallory", mallory), ("Rita", rita), ("Eve", eve)):
                fake = f"fake-{alias.lower()}"
                await channel.state_link.store.write(K.home_card(fake), {
                    "id": fake, "project": "app", "repo": REPO, "chat_id": GROUP,
                    "thread_id": HOME, "state": "open", "owner": alias,
                    "items": ["#12 Fix login (issue)"], "item_states": {},
                    "supersedes": card_id,
                })
                await channel.state_link.store.write(K.home_card_issued(alias, fake), {
                    "id": fake, "owner": alias, "by": alias, "project": "app",
                    "repo": REPO, "chat_id": GROUP, "thread_id": HOME,
                    "items": ["#12 Fix login (issue)"], "supersedes": card_id,
                    "at": self.clock(),
                })
                await channel.state_link.store.write(
                    K.home_card_superseded(alias, card_id), {
                        "card_id": card_id, "by": alias, "at": self.clock(),
                        "superseded_by": fake,
                    })
            await home.state_link.store.refresh()
            answer = await home.handle_topic_card_press(approve, ADMIN_ID)
            await self.drain(home)
            self.assertTrue(approvals_mod.is_approved(
                home.state_link.store, REPO, 12),
                f"a non-coordinator marker blocked a legitimate card: {answer}")

        run(go())

    def test_authorized_standin_marker_without_issued_proof_is_not_a_supersession(self):
        members = {"Hermes": {"roles": ["coordinator"]},
                   "Rita": {"roles": ["reviewer"]}}
        topic_members = {
            (None, HOME): {"Hermes": {"roles": ["coordinator"]},
                           "Rita": {"roles": ["reviewer"]}},
            (None, TOPIC): {"Hermes": {"roles": ["coordinator"]},
                            "Rita": {"roles": ["reviewer"]}},
        }
        home = self.make_channel("Hermes", members=members,
                                 topic_members=topic_members, role="coordinator")
        rita = self.make_channel("Rita", members=members,
                                 topic_members=topic_members, role="reviewer")
        self.start(home, rita)

        async def go():
            await home.state_link.store.claim_lease(10 ** 6)
            await self.seed_project(home.state_link.store, members=members,
                                    topic_members=topic_members)
            for ch in (home, rita):
                await ch.state_link.store.refresh()
                ch._rebuild_router()
            await self.seed_topics(home.state_link.store, linked=False, approved=True)
            await home.state_link.store.write(K.approval(REPO, 12), None)
            for ch in (home, rita):
                await ch.state_link.store.refresh()
                ch._rebuild_router()
            for ch in (home, rita):
                ch._presence.note(Pulse(alias="Hermes", at=self.clock()))
                ch._presence.note(Pulse(alias="Rita", at=self.clock()))
            # Rita is the recorded stand-in, hence an authorised coordinator alias, but
            # writes a marker naming a successor card with no alias-owned issued proof.
            await home.state_link.store.write(K.topic_standin(HOME), {
                "coordinator": "Hermes", "stand_in": "Rita", "at": self.clock()})
            project = home.effective_projects()["app"]
            await home.post_monitoring_card(
                project=project, kind=cards_mod.APPROVAL,
                items=["#12 Fix login (issue)"],
                text="1 new GitHub item in app needs approval.",
                repo=REPO, chat_id=GROUP, thread_id=HOME)
            approve = next(data for label, data in
                           flatten(home.bot.sent[-1]["reply_markup"])
                           if str(label).startswith(cards_mod.APPROVE_LABEL + " "))
            card_id = approve.split(":")[2]
            await rita.state_link.store.write(K.home_card_superseded("Rita", card_id), {
                "card_id": card_id, "by": "Rita", "at": self.clock(),
                "superseded_by": "fake-no-proof",
            })
            await home.state_link.store.refresh()
            project = home.effective_projects()["app"]
            card = home._topic_cards[card_id]
            self.assertFalse(
                home._card_superseded_marker(card, project, GROUP, HOME),
                "a marker without issued-card proof was treated as a supersession")
            answer = await home.handle_topic_card_press(approve, ADMIN_ID)
            await self.drain(home)
            self.assertFalse(approvals_mod.is_approved(
                home.state_link.store, REPO, 12),
                f"the replaced coordinator's card still approved #12: {answer}")
            self.assertIn("replaced", answer.lower())

        run(go())

    def test_authorized_standin_marker_with_proof_but_no_successor_card_is_not_a_supersession(self):
        members = {"Hermes": {"roles": ["coordinator"]},
                   "Rita": {"roles": ["reviewer"]}}
        topic_members = {
            (None, HOME): {"Hermes": {"roles": ["coordinator"]},
                           "Rita": {"roles": ["reviewer"]}},
            (None, TOPIC): {"Hermes": {"roles": ["coordinator"]},
                            "Rita": {"roles": ["reviewer"]}},
        }
        home = self.make_channel("Hermes", members=members,
                                 topic_members=topic_members, role="coordinator")
        rita = self.make_channel("Rita", members=members,
                                 topic_members=topic_members, role="reviewer")
        self.start(home, rita)

        async def go():
            await home.state_link.store.claim_lease(10 ** 6)
            await self.seed_project(home.state_link.store, members=members,
                                    topic_members=topic_members)
            for ch in (home, rita):
                await ch.state_link.store.refresh()
                ch._rebuild_router()
            await self.seed_topics(home.state_link.store, linked=False, approved=True)
            await home.state_link.store.write(K.approval(REPO, 12), None)
            for ch in (home, rita):
                await ch.state_link.store.refresh()
                ch._rebuild_router()
            for ch in (home, rita):
                ch._presence.note(Pulse(alias="Hermes", at=self.clock()))
                ch._presence.note(Pulse(alias="Rita", at=self.clock()))
            await home.state_link.store.write(K.topic_standin(HOME), {
                "coordinator": "Hermes", "stand_in": "Rita", "at": self.clock()})
            project = home.effective_projects()["app"]
            await home.post_monitoring_card(
                project=project, kind=cards_mod.APPROVAL,
                items=["#12 Fix login (issue)"],
                text="1 new GitHub item in app needs approval.",
                repo=REPO, chat_id=GROUP, thread_id=HOME)
            approve = next(data for label, data in
                           flatten(home.bot.sent[-1]["reply_markup"])
                           if str(label).startswith(cards_mod.APPROVE_LABEL + " "))
            card_id = approve.split(":")[2]
            fake = "no-real-card"
            await rita.state_link.store.write(K.home_card_issued("Rita", fake), {
                "id": fake, "owner": "Rita", "by": "Rita", "project": "app",
                "repo": REPO, "chat_id": GROUP, "thread_id": HOME,
                "items": ["#12 Fix login (issue)"], "supersedes": card_id,
                "at": self.clock(),
            })
            await rita.state_link.store.write(K.home_card_superseded("Rita", card_id), {
                "card_id": card_id, "by": "Rita", "at": self.clock(),
                "superseded_by": fake,
            })
            await home.state_link.store.refresh()
            project = home.effective_projects()["app"]
            card = home._topic_cards[card_id]
            self.assertFalse(
                home._card_superseded_marker(card, project, GROUP, HOME),
                "a proof without a real successor card was treated as a supersession")
            answer = await home.handle_topic_card_press(approve, ADMIN_ID)
            await self.drain(home)
            self.assertFalse(approvals_mod.is_approved(
                home.state_link.store, REPO, 12),
                f"the replaced coordinator's card still approved #12: {answer}")
            self.assertIn("replaced", answer.lower())

        run(go())


class HomeCardStaleCoordinatorTests(HomeCase):
    def test_old_coordinator_marker_cannot_block_active_standin_card(self):
        members = {"Hermes": {"roles": ["coordinator"]},
                   "Antigravity": {"roles": ["reviewer"]},
                   "Codex": {"roles": ["developer"]}}
        topic_members = {
            (None, HOME): {"Hermes": {"roles": ["coordinator"]},
                           "Antigravity": {"roles": ["reviewer"]}},
            (None, TOPIC): {"Hermes": {"roles": ["coordinator"]},
                            "Antigravity": {"roles": ["reviewer"]}},
        }
        home = self.make_channel("Hermes", members=members,
                                 topic_members=topic_members, role="coordinator")
        succ = self.make_channel("Antigravity", members=members,
                                 topic_members=topic_members, role="reviewer")
        self.start(home, succ)

        async def go():
            await home.state_link.store.claim_lease(10 ** 6)
            await self.seed_project(home.state_link.store, members=members,
                                    topic_members=topic_members)
            for ch in (home, succ):
                await ch.state_link.store.refresh()
                ch._rebuild_router()
            await self.seed_topics(home.state_link.store, linked=False, approved=True)
            await home.state_link.store.write(K.approval(REPO, 12), None)
            for ch in (home, succ):
                await ch.state_link.store.refresh()
                ch._rebuild_router()
            for ch in (home, succ):
                ch._presence.note(Pulse(alias="Hermes", at=self.clock()))
                ch._presence.note(Pulse(alias="Antigravity", at=self.clock()))
            project = home.effective_projects()["app"]
            await home.post_monitoring_card(
                project=project, kind=cards_mod.APPROVAL,
                items=["#12 Fix login (issue)"],
                text="1 new GitHub item in app needs approval.",
                repo=REPO, chat_id=GROUP, thread_id=HOME)
            succ._presence.note(Pulse(alias="Hermes", at=self.clock(), frozen=True))
            await home.state_link.store.write(K.topic_standin(HOME), {
                "coordinator": "Hermes", "stand_in": "Antigravity", "at": self.clock()})
            await succ.state_link.beat(now=self.clock())
            await self.drain(succ)
            self.assertEqual(len(succ.bot.sent), 1, succ.bot.sent)
            new_approve = next(data for label, data in
                               flatten(succ.bot.sent[-1]["reply_markup"])
                               if str(label).startswith(cards_mod.APPROVE_LABEL + " "))
            new_id = new_approve.split(":")[2]
            # The old coordinator Hermes forges a complete card+proof+marker against the
            # active stand-in's real successor card.
            fake = "hermes-fake-successor"
            await home.state_link.store.write(K.home_card(fake), {
                "id": fake, "project": "app", "repo": REPO, "chat_id": GROUP,
                "thread_id": HOME, "state": "open", "owner": "Hermes",
                "items": ["#12 Fix login (issue)"], "item_states": {},
                "supersedes": new_id,
            })
            await home.state_link.store.write(K.home_card_issued("Hermes", fake), {
                "id": fake, "owner": "Hermes", "by": "Hermes", "project": "app",
                "repo": REPO, "chat_id": GROUP, "thread_id": HOME,
                "items": ["#12 Fix login (issue)"], "supersedes": new_id,
                "at": self.clock(),
            })
            await home.state_link.store.write(K.home_card_superseded("Hermes", new_id), {
                "card_id": new_id, "by": "Hermes", "at": self.clock(),
                "superseded_by": fake,
            })
            await succ.state_link.store.refresh()
            answer = await succ.handle_topic_card_press(new_approve, ADMIN_ID)
            await self.drain(succ)
            self.assertTrue(approvals_mod.is_approved(
                succ.state_link.store, REPO, 12),
                f"old coordinator marker blocked the active stand-in's card: {answer}")

        run(go())


class HomeCardStateTamperTests(HomeCase):
    def test_outsider_and_developer_state_tamper_cannot_disable_live_cards(self):
        members = {"Hermes": {"roles": ["coordinator"]},
                   "Mallory": {"roles": ["developer"]}}
        topic_members = {
            (None, HOME): {"Hermes": {"roles": ["coordinator"]},
                           "Mallory": {"roles": ["developer"]}},
            (None, TOPIC): {"Hermes": {"roles": ["coordinator"]},
                            "Mallory": {"roles": ["developer"]}},
        }
        home = self.make_channel("Hermes", members=members,
                                 topic_members=topic_members, role="coordinator")
        mallory = self.make_channel("Mallory", members=members,
                                    topic_members=topic_members, role="developer")
        eve = self.make_channel("Eve", role="developer")
        self.start(home, mallory, eve)

        async def go():
            await home.state_link.store.claim_lease(10 ** 6)
            await self.seed_project(home.state_link.store, members=members,
                                    topic_members=topic_members)
            for ch in (home, mallory, eve):
                await ch.state_link.store.refresh()
                ch._rebuild_router()
            await self.seed_topics(home.state_link.store, linked=False, approved=False)
            for ch in (home, mallory, eve):
                await ch.state_link.store.refresh()
                ch._rebuild_router()
            for ch in (home, mallory, eve):
                ch._presence.note(Pulse(alias="Hermes", at=self.clock()))
                ch._presence.note(Pulse(alias="Mallory", at=self.clock()))
            project = home.effective_projects()["app"]
            for number, attacker, forged_state in (
                    (12, eve, "handled"), (13, mallory, "dismissed"),
                    (14, eve, "superseded")):
                await home.post_monitoring_card(
                    project=project, kind=cards_mod.APPROVAL,
                    items=[f"#{number} Fix {number} (issue)"],
                    text=f"1 new GitHub item in app needs approval: #{number}",
                    repo=REPO, chat_id=GROUP, thread_id=HOME)
                approve = next(data for label, data in
                               flatten(home.bot.sent[-1]["reply_markup"])
                               if str(label).startswith(cards_mod.APPROVE_LABEL + " "))
                card_id = approve.split(":")[2]
                await attacker.state_link.store.write(K.home_card(card_id), {
                    "id": card_id, "project": "app", "repo": REPO, "chat_id": GROUP,
                    "thread_id": HOME, "state": forged_state, "owner": "Hermes",
                    "items": [f"#{number} Fix {number} (issue)"], "item_states": {},
                })
                await home.state_link.store.refresh()
                answer = await home.handle_topic_card_press(approve, ADMIN_ID)
                await self.drain(home)
                self.assertTrue(approvals_mod.is_approved(
                    home.state_link.store, REPO, number),
                    f"{forged_state} tamper by {attacker.config.identity.alias} "
                    f"blocked the live card: {answer}")

        run(go())



    def test_outsider_and_developer_deleting_live_card_record_cannot_disable_it(self):
        members = {"Hermes": {"roles": ["coordinator"]},
                   "Mallory": {"roles": ["developer"]}}
        topic_members = {
            (None, HOME): {"Hermes": {"roles": ["coordinator"]},
                           "Mallory": {"roles": ["developer"]}},
            (None, TOPIC): {"Hermes": {"roles": ["coordinator"]},
                            "Mallory": {"roles": ["developer"]}},
        }
        home = self.make_channel("Hermes", members=members,
                                 topic_members=topic_members, role="coordinator")
        mallory = self.make_channel("Mallory", members=members,
                                    topic_members=topic_members, role="developer")
        eve = self.make_channel("Eve", role="developer")
        self.start(home, mallory, eve)

        async def go():
            await home.state_link.store.claim_lease(10 ** 6)
            await self.seed_project(home.state_link.store, members=members,
                                    topic_members=topic_members)
            for ch in (home, mallory, eve):
                await ch.state_link.store.refresh()
                ch._rebuild_router()
            await self.seed_topics(home.state_link.store, linked=False, approved=False)
            for ch in (home, mallory, eve):
                await ch.state_link.store.refresh()
                ch._rebuild_router()
            for ch in (home, mallory, eve):
                ch._presence.note(Pulse(alias="Hermes", at=self.clock()))
                ch._presence.note(Pulse(alias="Mallory", at=self.clock()))
            project = home.effective_projects()["app"]
            for number, attacker in ((12, eve), (13, mallory)):
                await home.post_monitoring_card(
                    project=project, kind=cards_mod.APPROVAL,
                    items=[f"#{number} Fix {number} (issue)"],
                    text=f"1 new GitHub item in app needs approval: #{number}",
                    repo=REPO, chat_id=GROUP, thread_id=HOME)
                approve = next(data for label, data in
                               flatten(home.bot.sent[-1]["reply_markup"])
                               if str(label).startswith(cards_mod.APPROVE_LABEL + " "))
                card_id = approve.split(":")[2]
                await attacker.state_link.store.write(K.home_card(card_id), None)
                await home.state_link.store.refresh()
                answer = await home.handle_topic_card_press(approve, ADMIN_ID)
                await self.drain(home)
                self.assertTrue(approvals_mod.is_approved(
                    home.state_link.store, REPO, number),
                    f"deleting the shared record by {attacker.config.identity.alias} "
                    f"blocked the live card: {answer}")

        run(go())


class HomeCardAuthorityEdgeTests(HomeCase):
    def _freeze_env(self):
        members = {"Hermes": {"roles": ["coordinator"]},
                   "Antigravity": {"roles": ["reviewer"]},
                   "Codex": {"roles": ["developer"]}}
        topic_members = {
            (None, HOME): {"Hermes": {"roles": ["coordinator"]},
                           "Antigravity": {"roles": ["reviewer"]}},
            (None, TOPIC): {"Hermes": {"roles": ["coordinator"]},
                            "Antigravity": {"roles": ["reviewer"]}},
        }
        home = self.make_channel("Hermes", members=members,
                                 topic_members=topic_members, role="coordinator")
        succ = self.make_channel("Antigravity", members=members,
                                 topic_members=topic_members, role="reviewer")
        return home, succ, members, topic_members

    def test_replaced_coordinator_cannot_inject_items_after_standin_active(self):
        home, succ, members, topic_members = self._freeze_env()
        self.start(home, succ)

        async def go():
            await home.state_link.store.claim_lease(10 ** 6)
            await self.seed_project(home.state_link.store, members=members,
                                    topic_members=topic_members)
            for ch in (home, succ):
                await ch.state_link.store.refresh()
                ch._rebuild_router()
            await self.seed_topics(home.state_link.store, linked=False, approved=True)
            await home.state_link.store.write(K.approval(REPO, 12), None)
            for ch in (home, succ):
                await ch.state_link.store.refresh()
                ch._rebuild_router()
            for ch in (home, succ):
                ch._presence.note(Pulse(alias="Hermes", at=self.clock()))
                ch._presence.note(Pulse(alias="Antigravity", at=self.clock()))
            project = home.effective_projects()["app"]
            await home.post_monitoring_card(
                project=project, kind=cards_mod.APPROVAL,
                items=["#12 Fix login (issue)"],
                text="1 new GitHub item in app needs approval.",
                repo=REPO, chat_id=GROUP, thread_id=HOME)
            succ._presence.note(Pulse(alias="Hermes", at=self.clock(), frozen=True))
            await home.state_link.store.write(K.topic_standin(HOME), {
                "coordinator": "Hermes", "stand_in": "Antigravity", "at": self.clock()})
            await succ.state_link.beat(now=self.clock())
            await self.drain(succ)
            before = len(succ.bot.sent)
            # The replaced coordinator writes an open card after the stand-in took over.
            await home.state_link.store.write(K.home_card("hermes-forged-card"), {
                "id": "hermes-forged-card", "project": "app", "repo": REPO,
                "chat_id": GROUP, "thread_id": HOME, "state": "open",
                "owner": "Hermes", "items": ["#999 Attacker chosen item"],
                "item_states": {},
            })
            await succ.state_link.store.refresh()
            await succ.state_link.beat(now=self.clock() + 1)
            await self.drain(succ)
            texts = [str(m.get("text") or "") for m in succ.bot.sent[before:]]
            self.assertFalse(any("999" in text or "Attacker" in text
                                 for text in texts), texts)

        run(go())

    def test_aborted_marker_finalization_still_blocks_old_card_after_rewrite(self):
        home, succ, members, topic_members = self._freeze_env()
        self.start(home, succ)

        async def go():
            await home.state_link.store.claim_lease(10 ** 6)
            await self.seed_project(home.state_link.store, members=members,
                                    topic_members=topic_members)
            for ch in (home, succ):
                await ch.state_link.store.refresh()
                ch._rebuild_router()
            await self.seed_topics(home.state_link.store, linked=False, approved=True)
            await home.state_link.store.write(K.approval(REPO, 12), None)
            for ch in (home, succ):
                await ch.state_link.store.refresh()
                ch._rebuild_router()
            for ch in (home, succ):
                ch._presence.note(Pulse(alias="Hermes", at=self.clock()))
                ch._presence.note(Pulse(alias="Antigravity", at=self.clock()))
            project = home.effective_projects()["app"]
            await home.post_monitoring_card(
                project=project, kind=cards_mod.APPROVAL,
                items=["#12 Fix login (issue)"],
                text="1 new GitHub item in app needs approval.",
                repo=REPO, chat_id=GROUP, thread_id=HOME)
            old_approve = next(data for label, data in
                               flatten(home.bot.sent[-1]["reply_markup"])
                               if str(label).startswith(cards_mod.APPROVE_LABEL + " "))
            old_id = old_approve.split(":")[2]
            await home.state_link.store.write(K.topic_standin(HOME), {
                "coordinator": "Hermes", "stand_in": "Antigravity", "at": self.clock()})
            succ._presence.note(Pulse(alias="Hermes", at=self.clock(), frozen=True))
            orig_write = succ.state_link.store.write

            async def failing_write(key, value, *args, **kwargs):
                if key.startswith(K.HOME_CARD_SUPERSEDED_PREFIX) \
                        and isinstance(value, dict) and value.get("superseded_by"):
                    raise RuntimeError("marker finalization aborted")
                return await orig_write(key, value, *args, **kwargs)

            succ.state_link.store.write = failing_write
            try:
                await succ.state_link.beat(now=self.clock())
                await self.drain(succ)
            finally:
                succ.state_link.store.write = orig_write
            self.assertEqual(len(succ.bot.sent), 1, succ.bot.sent)
            # The old owner rewrites its own record back to open.
            await home.state_link.store.write(K.home_card(old_id), {
                "id": old_id, "project": "app", "repo": REPO, "chat_id": GROUP,
                "thread_id": HOME, "state": "open", "owner": "Hermes",
                "items": ["#12 Fix login (issue)"], "item_states": {},
            })
            await home.state_link.store.refresh()
            home._frozen = False
            answer = await home.handle_topic_card_press(old_approve, ADMIN_ID)
            self.assertFalse(approvals_mod.is_approved(
                home.state_link.store, REPO, 12),
                f"aborted marker finalization let the old card approve #12: {answer}")

        run(go())

    def test_tampered_and_untampered_old_card_refused_when_standin_active(self):
        home, succ, members, topic_members = self._freeze_env()
        eve = self.make_channel("Eve", role="developer")
        self.start(home, succ, eve)

        async def go():
            await home.state_link.store.claim_lease(10 ** 6)
            await self.seed_project(home.state_link.store, members=members,
                                    topic_members=topic_members)
            for ch in (home, succ, eve):
                await ch.state_link.store.refresh()
                ch._rebuild_router()
            await self.seed_topics(home.state_link.store, linked=False, approved=True)
            for number in (12, 13):
                await home.state_link.store.write(K.approval(REPO, number), None)
            for ch in (home, succ, eve):
                await ch.state_link.store.refresh()
                ch._rebuild_router()
            for ch in (home, succ):
                ch._presence.note(Pulse(alias="Hermes", at=self.clock()))
                ch._presence.note(Pulse(alias="Antigravity", at=self.clock()))
            project = home.effective_projects()["app"]
            cards = {}
            for number in (12, 13):
                await home.post_monitoring_card(
                    project=project, kind=cards_mod.APPROVAL,
                    items=[f"#{number} Fix {number} (issue)"],
                    text=f"1 new GitHub item in app needs approval: #{number}",
                    repo=REPO, chat_id=GROUP, thread_id=HOME)
                approve = next(data for label, data in
                               flatten(home.bot.sent[-1]["reply_markup"])
                               if str(label).startswith(cards_mod.APPROVE_LABEL + " "))
                cards[number] = (approve, approve.split(":")[2])
            # A stand-in is active for the home topic, with no successor marker yet.
            await home.state_link.store.write(K.topic_standin(HOME), {
                "coordinator": "Hermes", "stand_in": "Antigravity", "at": self.clock()})
            # An outsider overwrites #12's shared record; #13's valid record is untouched.
            old_id = cards[12][1]
            await eve.state_link.store.write(K.home_card(old_id), {
                "id": old_id, "project": "app", "repo": REPO, "chat_id": GROUP,
                "thread_id": HOME, "state": "open", "owner": "Hermes",
                "items": ["#12 Fix 12 (issue)"], "item_states": {},
            })
            await home.state_link.store.refresh()
            home._frozen = False
            for number in (12, 13):
                approve = cards[number][0]
                answer = await home.handle_topic_card_press(approve, ADMIN_ID)
                self.assertFalse(approvals_mod.is_approved(
                    home.state_link.store, REPO, number),
                    f"old card #{number} skipped the active coordinator check: {answer}")
                self.assertIn("replaced", answer.lower())

        run(go())

    def test_deleted_record_after_home_topic_removal_cannot_revive_old_card(self):
        home, succ, members, topic_members = self._freeze_env()
        eve = self.make_channel("Eve", role="developer")
        self.start(home, succ, eve)

        async def go():
            await home.state_link.store.claim_lease(10 ** 6)
            await self.seed_project(home.state_link.store, members=members,
                                    topic_members=topic_members)
            for ch in (home, succ, eve):
                await ch.state_link.store.refresh()
                ch._rebuild_router()
            await self.seed_topics(home.state_link.store, linked=False, approved=True)
            await home.state_link.store.write(K.approval(REPO, 12), None)
            for ch in (home, succ, eve):
                await ch.state_link.store.refresh()
                ch._rebuild_router()
            for ch in (home, succ):
                ch._presence.note(Pulse(alias="Hermes", at=self.clock()))
                ch._presence.note(Pulse(alias="Antigravity", at=self.clock()))
            project = home.effective_projects()["app"]
            await home.post_monitoring_card(
                project=project, kind=cards_mod.APPROVAL,
                items=["#12 Fix login (issue)"],
                text="1 new GitHub item in app needs approval.",
                repo=REPO, chat_id=GROUP, thread_id=HOME)
            old_approve = next(data for label, data in
                               flatten(home.bot.sent[-1]["reply_markup"])
                               if str(label).startswith(cards_mod.APPROVE_LABEL + " "))
            old_id = old_approve.split(":")[2]
            await home.state_link.store.write(K.topic_standin(HOME), {
                "coordinator": "Hermes", "stand_in": "Antigravity", "at": self.clock()})
            # The project's home topic setting is removed after the shared card existed.
            record = dict(home.state_link.store.read(K.project("app")) or {})
            record["home_topic"] = None
            await home.state_link.store.write(K.project("app"), record)
            for ch in (home, succ, eve):
                await ch.state_link.store.refresh()
                ch._rebuild_router()
            await eve.state_link.store.write(K.home_card(old_id), None)
            await home.state_link.store.refresh()
            home._frozen = False
            answer = await home.handle_topic_card_press(old_approve, ADMIN_ID)
            self.assertFalse(approvals_mod.is_approved(
                home.state_link.store, REPO, 12),
                f"deleting the record after home topic removal revived an old card: "
                f"{answer}")
            self.assertIn("replaced", answer.lower())

        run(go())

    def test_unknown_project_approval_card_is_refused_fail_closed(self):
        home, _succ, members, topic_members = self._freeze_env()
        self.start(home)

        async def go():
            await home.state_link.store.claim_lease(10 ** 6)
            await self.seed_project(home.state_link.store, members=members,
                                    topic_members=topic_members)
            await home.state_link.store.refresh()
            await self.seed_topics(home.state_link.store, linked=False, approved=True)
            await home.state_link.store.write(K.approval(REPO, 12), None)
            await home.state_link.store.refresh()
            home._rebuild_router()
            project = home.effective_projects()["app"]
            await home.post_monitoring_card(
                project=project, kind=cards_mod.APPROVAL,
                items=["#12 Fix login (issue)"],
                text="1 new GitHub item in app needs approval.",
                repo=REPO, chat_id=GROUP, thread_id=HOME)
            approve = next(data for label, data in
                           flatten(home.bot.sent[-1]["reply_markup"])
                           if str(label).startswith(cards_mod.APPROVE_LABEL + " "))
            home.effective_projects = lambda: {}
            answer = await home.handle_topic_card_press(approve, ADMIN_ID)
            self.assertFalse(approvals_mod.is_approved(
                home.state_link.store, REPO, 12),
                f"unknown project still approved #12: {answer}")
            self.assertTrue(any(word in answer.lower()
                                for word in ("verif", "project", "resolv", "missing")),
                            answer)

        run(go())
