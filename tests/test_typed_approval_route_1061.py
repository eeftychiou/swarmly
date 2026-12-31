"""Acceptance tests for #1061: typed approvals get a route request, skipped ROUTE is reported.

Driven through the home topic admin message, the state-store beat and the ROUTE reply path.
"""

from __future__ import annotations

import unittest

from swarmly.state import approvals as approvals_mod
from swarmly.state import keys as K
from swarmly.state.records import Assignment, Link, Topic, now_iso
from tests.aio import run
from tests.test_home_coordinator_983 import GROUP, HOME, ISSUE, REPO, TOPIC, HomeCase, TokenScripted
from tests.test_telegram_channel import ADMIN_ID

PR = 13
URL = f"https://github.com/{REPO}/issues/{ISSUE}"
STAMP = "2026-12-25T00:00:00Z"


class TypedApprovalRouteCase(HomeCase):
    async def ready(self, home):
        store = home.state_link.store
        await store.claim_lease(10 ** 6)
        await self.seed_project(store)
        await store.refresh()
        for tid, title in ((HOME, "Home"), (TOPIC, "Login fixes")):
            await store.write(K.topic(tid), Topic(
                topic_id=tid, chat_id=GROUP, title=title, status="open",
                opened_by="admin", opened_at=STAMP, last_activity=STAMP,
                links=[]).to_dict())
        await store.refresh()
        home._rebuild_router()
        return store

    async def placement_off(self, home):
        """#1095: with home_placement off, an already placed item is skipped as before."""
        store = home.state_link.store
        rec = dict(store.read(K.project("app")) or {})
        rec["home_placement"] = False
        await store.write(K.project("app"), rec)
        await store.refresh()
        home._rebuild_router()

    async def approve_typed(self, home, text, *, message_id=1):
        await home.handle_event(self.admin(text, message_id=message_id))
        await self.drain(home)

    async def route_reply(self, home, adapter, line, *, message_id=200):
        adapter.replies = [line]
        await home.handle_event(self.admin("please check this", message_id=message_id))
        await self.drain(home)

    async def beat_route(self, home, adapter, line, *, now=None):
        adapter.replies = [line]
        await home.state_link.beat(now=self.clock() if now is None else now)
        await self.drain(home)

    def links(self, home, word="issues", number=ISSUE):
        store = home.state_link.store
        out = []
        for key in store.keys("topic/"):
            place = K.topic_of(key)
            if place is None or place[1] is not None:
                continue
            data = store.read(key) or {}
            for link in data.get("links") or ():
                if link.get("role") == "work" \
                        and (link.get("status") or "open") == "open" \
                        and str(link.get("ref") or "").endswith(f"/{word}/{number}"):
                    out.append(place[0])
        return out

    async def seed_work_link(self, store, number=ISSUE, *, kind="issue",
                             word="issues"):
        stamp = now_iso()
        link = Link(
            id=f"L{number}", provider="github", kind=kind,
            ref=f"https://github.com/{REPO}/{word}/{number}", role="work",
            title=f"#{number}", status="open", phase="development", phase_at=stamp,
            assignees=[Assignment(agent="Codex", role="developer",
                                  assigned_by="admin:1", assigned_at=stamp)],
            added_by="admin:1", added_at=stamp, updated_by="admin:1",
            updated_at=stamp)
        topic = Topic.from_dict(store.read(K.topic(TOPIC)))
        topic.links.append(link)
        await store.write(K.topic(TOPIC), topic.to_dict())
        await store.refresh()


class TypedApprovalTests(TypedApprovalRouteCase):
    def test_typed_approval_gets_a_route_request_and_route_new_opens_the_topic(self):
        adapter = TokenScripted()
        home = self.make_channel("Hermes", adapter=adapter)
        self.start(home)

        async def go():
            store = await self.ready(home)
            await self.approve_typed(
                home, f"Approve #{ISSUE} for review by the swarm", message_id=10)
            self.assertTrue(approvals_mod.is_approved(store, REPO, ISSUE))
            self.assertTrue(approvals_mod.is_waiting(store, REPO, ISSUE),
                            "a typed approval did not mark the item waiting")
            req = store.read(K.route(REPO, ISSUE))
            self.assertIsInstance(req, dict,
                                  "a typed approval did not get a route request")
            self.assertEqual(req.get("home_chat"), GROUP)
            self.assertEqual(req.get("home_thread"), HOME)
            await self.beat_route(
                home, adapter,
                f"ROUTE: #{ISSUE} new — Login fix | typed approval", now=self.clock() + 61)
            self.assertEqual(len(home.bot.created), 1, home.bot.created)
            self.assertIn("Login fix", home.bot.created[0][1])
            self.assertEqual(len(self.links(home)), 1)
            self.assertFalse(approvals_mod.is_waiting(store, REPO, ISSUE))

        run(go())

    def test_typed_approval_of_a_pull_request_gets_a_route_request_and_opens_a_topic(self):
        adapter = TokenScripted()
        home = self.make_channel("Hermes", adapter=adapter)
        self.start(home)

        async def go():
            store = await self.ready(home)
            await self.approve_typed(
                home, f"Approve https://github.com/{REPO}/pull/{PR} for review by the swarm",
                message_id=11)
            self.assertTrue(approvals_mod.is_approved(store, REPO, PR))
            waiting = approvals_mod.waiting_record(store, REPO, PR)
            self.assertIsInstance(waiting, dict)
            self.assertEqual(waiting.get("kind"), "pr",
                             f"typed PR approval was recorded as {waiting.get('kind')}")
            self.assertIsInstance(store.read(K.route(REPO, PR)), dict)
            await self.beat_route(
                home, adapter,
                f"ROUTE: #{PR} new — Review the PR | typed PR approval",
                now=self.clock() + 61)
            self.assertEqual(len(home.bot.created), 1, home.bot.created)
            links = self.links(home, "pull", PR)
            self.assertEqual(len(links), 1, links)
            self.assertNotIn(links[0], (HOME, TOPIC))

        run(go())

    def test_valid_route_without_an_open_request_opens_the_topic(self):
        adapter = TokenScripted()
        home = self.make_channel("Hermes", adapter=adapter)
        self.start(home)

        async def go():
            store = await self.ready(home)
            await approvals_mod.record_approval(store, REPO, ISSUE, by="admin:1",
                                                source="admin-message")
            await store.refresh()
            self.assertIsNone(store.read(K.route(REPO, ISSUE)))
            self.assertIsNone(store.read(K.waiting(REPO, ISSUE)))
            await self.route_reply(
                home, adapter,
                f"ROUTE: #{ISSUE} new — Login fix | no request open", message_id=20)
            self.assertEqual(len(home.bot.created), 1, home.bot.created)
            self.assertEqual(len(self.links(home)), 1)
            self.assertFalse(approvals_mod.is_waiting(store, REPO, ISSUE))

        run(go())

    def test_route_with_a_pull_request_url_opens_the_pr_topic(self):
        adapter = TokenScripted()
        home = self.make_channel("Hermes", adapter=adapter)
        self.start(home)

        async def go():
            store = await self.ready(home)
            await approvals_mod.record_approval(store, REPO, PR, by="admin:1",
                                                source="admin-message")
            await store.refresh()
            self.assertIsNone(store.read(K.route(REPO, PR)))
            await self.route_reply(
                home, adapter,
                f"ROUTE: https://github.com/{REPO}/pull/{PR} new — Review the PR | PR URL",
                message_id=21)
            self.assertEqual(len(home.bot.created), 1, home.bot.created)
            self.assertEqual(len(self.links(home, "pull", PR)), 1,
                             "a ROUTE: <pr_url> new line did not open a PR topic")
            self.assertEqual(self.links(home), [])
            self.assertFalse(approvals_mod.is_waiting(store, REPO, PR))

        run(go())

    def test_typed_approval_with_no_route_coordinator_requests_no_route(self):
        adapter = TokenScripted()
        home = self.make_channel("Hermes", adapter=adapter)
        self.start(home)
        home.routing_coordinator = lambda *_a: ""

        async def go():
            store = await self.ready(home)
            await self.approve_typed(
                home, f"Approve #{ISSUE} for review by the swarm", message_id=12)
            self.assertTrue(approvals_mod.is_approved(store, REPO, ISSUE))
            self.assertFalse(approvals_mod.is_waiting(store, REPO, ISSUE),
                             "no route coordinator, yet the item was marked waiting")
            self.assertIsNone(store.read(K.route(REPO, ISSUE)),
                              "no route coordinator, yet a route request was recorded")

        run(go())


class RouteSkipReportTests(TypedApprovalRouteCase):
    def _skips(self, captured):
        return [r.getMessage() for r in captured.records
                if "skipped control line" in r.getMessage()]

    def test_route_for_an_unapproved_item_opens_nothing_and_reports_the_reason(self):
        adapter = TokenScripted()
        home = self.make_channel("Hermes", adapter=adapter)
        self.start(home)

        async def go():
            await self.ready(home)
            await self.route_reply(
                home, adapter,
                f"ROUTE: #{ISSUE} new — Login fix | not approved yet", message_id=30)
            self.assertEqual(home.bot.created, [], "an unapproved item opened a topic")
            self.assertEqual(self.links(home), [])
            skipped = [t for t in self.sent_texts(home) if "ROUTE skipped" in t]
            self.assertEqual(len(skipped), 1, skipped)
            self.assertIn("not approved", skipped[0])
            await self.drain(home)

        with self.assertLogs("swarmly.telegram", level="WARNING") as captured:
            run(go())
        logs = "\n".join(self._skips(captured))
        self.assertIn("not approved", logs)
        self.assertIn(f"#{ISSUE}", logs)

    def test_route_for_a_wrong_project_opens_nothing_and_reports_the_reason(self):
        adapter = TokenScripted()
        home = self.make_channel("Hermes", adapter=adapter)
        self.start(home)

        async def go():
            await self.ready(home)
            await self.route_reply(
                home, adapter,
                "ROUTE: other/repo#12 new — Elsewhere | wrong repo", message_id=31)
            self.assertEqual(home.bot.created, [])
            skipped = [t for t in self.sent_texts(home) if "ROUTE skipped" in t]
            self.assertEqual(len(skipped), 1, skipped)
            self.assertIn("wrong project", skipped[0])
            await self.drain(home)

        with self.assertLogs("swarmly.telegram", level="WARNING") as captured:
            run(go())
        logs = "\n".join(self._skips(captured))
        self.assertIn("wrong project", logs)

    def test_route_for_an_item_already_in_a_topic_opens_nothing_and_reports(self):
        adapter = TokenScripted()
        home = self.make_channel("Hermes", adapter=adapter)
        self.start(home)

        async def go():
            store = await self.ready(home)
            await self.placement_off(home)
            await approvals_mod.record_approval(store, REPO, ISSUE, by="admin:1",
                                                source="admin-message")
            await self.seed_work_link(store)
            await self.route_reply(
                home, adapter,
                f"ROUTE: #{ISSUE} new — Login fix | already working", message_id=32)
            self.assertEqual(home.bot.created, [])
            self.assertEqual(self.links(home), [TOPIC])
            skipped = [t for t in self.sent_texts(home) if "ROUTE skipped" in t]
            self.assertEqual(len(skipped), 1, skipped)
            self.assertIn("already in a topic", skipped[0])
            await self.drain(home)

        with self.assertLogs("swarmly.telegram", level="WARNING") as captured:
            run(go())
        logs = "\n".join(self._skips(captured))
        self.assertIn("already in a topic", logs)

    def test_route_past_the_deadline_opens_nothing_and_reports(self):
        adapter = TokenScripted()
        home = self.make_channel("Hermes", adapter=adapter)
        self.start(home)

        async def go():
            store = await self.ready(home)
            await approvals_mod.record_approval(store, REPO, ISSUE, by="admin:1",
                                                source="admin-message")
            await approvals_mod.mark_waiting(
                store, REPO, ISSUE, ref=URL, kind="issue", title="Fix login",
                project="app", by="admin:1", manual=False)
            await store.write(K.route(REPO, ISSUE), {
                "id": "r1", "repo": REPO, "number": ISSUE, "ref": URL,
                "kind": "issue", "title": "Fix login", "project": "app",
                "home_chat": GROUP, "home_thread": HOME,
                "requested_at": self.clock() - 700,
                "deadline": self.clock() - 100})
            await store.refresh()
            await self.route_reply(
                home, adapter,
                f"ROUTE: #{ISSUE} new — Login fix | too late", message_id=33)
            self.assertEqual(home.bot.created, [])
            self.assertEqual(self.links(home), [])
            skipped = [t for t in self.sent_texts(home) if "ROUTE skipped" in t]
            self.assertEqual(len(skipped), 1, skipped)
            self.assertIn("past the deadline", skipped[0])
            await self.drain(home)

        with self.assertLogs("swarmly.telegram", level="WARNING") as captured:
            run(go())
        logs = "\n".join(self._skips(captured))
        self.assertIn("past the deadline", logs)

    def test_route_for_a_pr_already_in_a_topic_with_a_bare_hash_is_skipped(self):
        adapter = TokenScripted()
        home = self.make_channel("Hermes", adapter=adapter)
        self.start(home)

        async def go():
            store = await self.ready(home)
            await self.placement_off(home)
            await approvals_mod.record_approval(store, REPO, PR, by="admin:1",
                                                source="admin-message")
            await self.seed_work_link(store, PR, kind="pr", word="pull")
            await self.route_reply(
                home, adapter,
                f"ROUTE: #{PR} new — Review the PR | already working", message_id=34)
            self.assertEqual(home.bot.created, [])
            self.assertEqual(len(self.links(home, "pull", PR)), 1)
            skipped = [t for t in self.sent_texts(home) if "ROUTE skipped" in t]
            self.assertEqual(len(skipped), 1, skipped)
            self.assertIn("already in a topic", skipped[0])
            await self.drain(home)

        with self.assertLogs("swarmly.telegram", level="WARNING") as captured:
            run(go())
        logs = "\n".join(self._skips(captured))
        self.assertIn("already in a topic", logs)


if __name__ == "__main__":
    unittest.main()
