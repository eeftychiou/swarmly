"""Acceptance tests for #1156: a home order links the item when needed and wakes the topic coordinator."""

from __future__ import annotations

import unittest

from swarmly.state import keys as K
from swarmly.state.records import Topic
from tests.aio import run
from tests.test_home_control_1138 import (
    HOME,
    REPO,
    T1,
    T2,
    HomeControlCase,
    assignment,
    work,
)
from tests.test_home_topic_messages_982 import MessageCase
from tests.test_telegram_channel import GROUP, event


class HomeOrderLinksWakesTests(HomeControlCase):
    def _home(self, replies=""):
        home = self.make_channel("Hermes", replies=[replies] if replies else [])
        self.start(home)
        return home

    def _prompts(self, home, needle, tid=T2):
        adapter = home._adapter_for(GROUP, HOME)
        return [msg.text or "" for msg in adapter.seen
                if msg.context_id == f"tg-{tid}" and needle in (msg.text or "")]

    def test_home_assign_links_an_unlinked_item_and_wakes_the_coordinator_once(self):
        home = self._home()
        adapter = home._adapter_for(GROUP, HOME)

        async def go():
            store = home.state_link.store
            await store.claim_lease(10 ** 6)
            await self.seed_home(home, topics={HOME: [], T1: [], T2: []},
                                 approvals=(12,))
            await store.refresh()
            await self.home_reply(
                home, "ASSIGN: @Codex #12 as developer in 82")
            link = self.link_of(home, T2, 12)
            self.assertIsNotNone(link, "home's assign did not link the item as work")
            self.assertEqual(link.role, "work")
            self.assertEqual([(a.agent, a.role) for a in link.assignees],
                             [("Codex", "developer")])
            self.assertIsNone(self.link_of(home, T1, 12))
            self.assertFalse(any("refused" in t.lower()
                                 for t in self.sent_texts(home)),
                             self.sent_texts(home))
            wakes = self._prompts(home, "ASSIGN: @Codex #12 as developer")
            self.assertEqual(len(wakes), 1,
                             f"expected one coordinator wake, got {len(wakes)} "
                             f"of {[m.text for m in adapter.seen]}")
            self.assertIn("#12", wakes[0])

        run(go())

    def test_home_phase_links_an_unlinked_item_as_work_first(self):
        home = self._home()
        adapter = home._adapter_for(GROUP, HOME)

        async def go():
            store = home.state_link.store
            await store.claim_lease(10 ** 6)
            await self.seed_home(home, topics={HOME: [], T1: [], T2: []},
                                 approvals=(12,))
            await store.refresh()
            await self.home_reply(
                home, "PHASE: #12 blocked in 82 — waiting on CI")
            link = self.link_of(home, T2, 12)
            self.assertIsNotNone(link, "home's phase did not link the item as work")
            self.assertEqual(link.role, "work")
            self.assertEqual(link.phase, "blocked")
            self.assertEqual(link.blocked_on, "waiting on CI")
            self.assertFalse(any("refused" in t.lower()
                                 for t in self.sent_texts(home)),
                             self.sent_texts(home))
            self.assertEqual(len(adapter.seen), 1,
                             "a phase-only home order woke the coordinator")

        run(go())

    def test_refused_home_assign_links_nothing_and_wakes_nobody(self):
        home = self._home()
        adapter = home._adapter_for(GROUP, HOME)

        async def go():
            store = home.state_link.store
            await store.claim_lease(10 ** 6)
            await self.seed_home(home, topics={HOME: [], T1: [], T2: []},
                                 approvals=())
            await store.refresh()
            await self.home_reply(
                home, "ASSIGN: @Codex #12 as developer in 82")
            self.assertIsNone(self.link_of(home, T2, 12))
            self.assertTrue(any("not approved" in t.lower()
                                for t in self.sent_texts(home)),
                            self.sent_texts(home))
            self.assertFalse(
                any(msg.context_id == f"tg-{T2}" for msg in adapter.seen),
                "a refused home assign woke the coordinator")
            self.assertEqual(self.messages(home), [])

        run(go())

    def test_home_assign_and_phase_in_one_reply_wake_the_coordinator_once(self):
        home = self._home()
        adapter = home._adapter_for(GROUP, HOME)

        async def go():
            store = home.state_link.store
            await store.claim_lease(10 ** 6)
            await self.seed_home(home, topics={HOME: [], T1: [], T2: []},
                                 approvals=(12,))
            await store.refresh()
            await self.home_reply(
                home,
                "ASSIGN: @Codex #12 as developer in 82\n"
                "PHASE: #12 review in 82")
            link = self.link_of(home, T2, 12)
            self.assertIsNotNone(link)
            self.assertEqual(link.phase, "review")
            wakes = self._prompts(home, "ASSIGN: @Codex #12 as developer")
            self.assertEqual(len(wakes), 1,
                             f"expected one coordinator wake, got {len(wakes)} "
                             f"of {[m.text for m in adapter.seen]}")
            self.assertIn("PHASE: #12 review", wakes[0])

        run(go())

    def test_two_home_assigns_in_one_topic_wake_the_coordinator_once(self):
        home = self._home()
        adapter = home._adapter_for(GROUP, HOME)

        async def go():
            store = home.state_link.store
            await store.claim_lease(10 ** 6)
            await self.seed_home(home, topics={HOME: [], T1: [], T2: []},
                                 approvals=(12, 13))
            await store.refresh()
            await self.home_reply(
                home,
                "ASSIGN: @Codex #12 as developer in 82\n"
                "ASSIGN: @Reasonix #13 as developer in 82")
            self.assertEqual(
                [a.agent for a in self.link_of(home, T2, 12).assignees], ["Codex"])
            self.assertEqual(
                [a.agent for a in self.link_of(home, T2, 13).assignees], ["Reasonix"])
            wakes = self._prompts(home, "ASSIGN: @Codex #12 as developer")
            self.assertEqual(len(wakes), 1,
                             f"expected one coordinator wake, got {len(wakes)} "
                             f"of {[m.text for m in adapter.seen]}")
            self.assertIn("ASSIGN: @Reasonix #13 as developer", wakes[0])

        run(go())

    def test_refused_assign_on_a_linked_item_wakes_nobody(self):
        home = self._home()
        adapter = home._adapter_for(GROUP, HOME)

        async def go():
            store = home.state_link.store
            await store.claim_lease(10 ** 6)
            await self.seed_home(home, topics={
                HOME: [], T1: [],
                T2: [work(12, "L1", assignees=[assignment("Codex")])]},
                approvals=(12,))
            await store.refresh()
            await self.home_reply(
                home, "ASSIGN: @Reasonix #12 as developer in 82")
            link = self.link_of(home, T2, 12)
            self.assertEqual([(a.agent, a.role) for a in link.assignees],
                             [("Codex", "developer")])
            self.assertFalse(
                any(msg.context_id == f"tg-{T2}" for msg in adapter.seen),
                "a refused home assign woke the coordinator")
            self.assertEqual(self.messages(home), [])

        run(go())

    def test_home_assign_moves_work_from_another_topic_and_wakes_once(self):
        home = self._home()
        adapter = home._adapter_for(GROUP, HOME)

        async def go():
            store = home.state_link.store
            await store.claim_lease(10 ** 6)
            await self.seed_home(home, topics={
                HOME: [], T1: [work(12, "L1", assignees=[])], T2: []},
                approvals=(12,))
            await store.refresh()
            await self.home_reply(
                home, "ASSIGN: @Reasonix #12 as developer in 82")
            moved = self.link_of(home, T2, 12)
            self.assertIsNotNone(moved, "the one-step move did not reach topic 82")
            self.assertEqual(moved.role, "work")
            self.assertEqual([(a.agent, a.role) for a in moved.assignees],
                             [("Reasonix", "developer")])
            old = self.link_of(home, T1, 12, role="reference")
            self.assertIsNotNone(old, "the old topic must keep a reference")
            self.assertIsNone(self.link_of(home, T1, 12, role="work"))
            self.assertTrue(any("Moved #12" in t for t in self.sent_texts(home)),
                            self.sent_texts(home))
            wakes = self._prompts(home, "ASSIGN: @Reasonix #12 as developer")
            self.assertEqual(len(wakes), 1,
                             f"expected one coordinator wake, got {len(wakes)} "
                             f"of {[m.text for m in adapter.seen]}")

        run(go())


class HomeOrderWakeOtherBotTests(MessageCase):
    def test_other_bot_coordinator_is_woken_once_with_the_order(self):
        home = self.make_channel("Hermes")
        topic = self.make_channel("Codex", replies="on it")
        self.start(home, topic)

        async def go():
            store = home.state_link.store
            await store.claim_lease(10 ** 6)
            topic_members = {
                (None, HOME): {"Hermes": {"roles": ["coordinator"]}},
                (None, 81): {"Codex": {"roles": ["coordinator"]},
                             "Hermes": {"roles": ["coordinator"]}},
            }
            await self.seed_project(store, topic_members=topic_members)
            await store.refresh()
            await self.seed_topics(store, linked=False)
            home._rebuild_router()
            topic._rebuild_router()
            adapter = home._adapter_for(GROUP, HOME)
            adapter.replies = ["ASSIGN: @Hermes #12 as developer in 81"]
            await home.handle_event(self.admin("assign it", thread_id=HOME,
                                               message_id=40))
            await self.drain(home)
            await store.refresh()
            link = None
            data = store.read(K.topic(81)) or {}
            for raw in data.get("links") or []:
                if raw.get("role") == "work" and str(raw.get("ref") or "").endswith(
                        "/issues/12"):
                    link = raw
            self.assertIsNotNone(link, "home's assign did not link the item as work")
            self.assertEqual(len(topic._adapter.seen), 0)
            self.assertEqual(len(self.messages(home)), 1,
                             self.messages(home))
            await topic.state_link.beat(now=self.clock())
            await self.drain(topic)
            self.assertEqual(len(topic._adapter.seen), 1,
                             [m.text for m in topic._adapter.seen])
            prompt = topic._adapter.seen[0].text or ""
            self.assertIn("#12", prompt)
            self.assertIn("ASSIGN: @Hermes #12 as developer", prompt)
            await topic.state_link.beat(now=self.clock() + 1)
            await self.drain(topic)
            self.assertEqual(len(topic._adapter.seen), 1,
                             "the coordinator was woken more than once")

        run(go())


if __name__ == "__main__":
    unittest.main()
