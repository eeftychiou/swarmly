"""Acceptance tests for #1062: home checks who already builds an item before routing.

Driven through the approval card, the route beat and the peer start check; the parent run
fails on assertions about the work link and the routing prompt.
"""

from __future__ import annotations

import unittest

from swarmly.state import approvals as approvals_mod
from swarmly.state import keys as K
from swarmly.state.records import Topic
from swarmly.telegram import topic_cards as cards_mod
from swarmly.telegram import home_coordinator as hc
from tests.aio import run
from tests.test_build_record_1067 import BuildRecordCase, ITEM, T1, T2, event
from tests.test_home_coordinator_983 import (GROUP, HOME, ISSUE, REPO, TOPIC, HomeCase,
                                             TokenScripted)
from tests.test_telegram_channel import ADMIN_ID, event as platform_event
from tests.test_topic_cards import flatten

STAMP = "2026-12-25T00:00:00Z"
SINCE = 1_800_000_000.0  # 2027-01-15T08:00:00Z


def _button(markup, needle):
    for label, data in flatten(markup):
        if needle.lower() in str(label).lower():
            return data
    return None


class HomeBuildCase(HomeCase):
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

    async def seed_build(self, store, *, repo=REPO, number=ISSUE, topic=TOPIC,
                         agent="Codex", since=SINCE):
        await store.write(K.build(repo, number), {
            "repo": repo, "number": int(number), "agent": agent,
            "chat": GROUP, "topic": topic, "since": float(since),
            "claim": f"claim-{number}"})

    def links(self, home, number=ISSUE):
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
                        and str(link.get("ref") or "").endswith(f"/issues/{number}"):
                    out.append(place[0])
        return out

    async def post_card(self, home):
        project = home.effective_projects()["app"]
        await home.post_monitoring_card(
            project=project, kind=cards_mod.APPROVAL,
            items=[f"#{ISSUE} Fix login (issue)"],
            text="New GitHub item in app needs approval.", repo=REPO,
            chat_id=GROUP, thread_id=HOME)
        return home.bot.sent[-1]["reply_markup"]


class HomeApprovalBuildTests(HomeBuildCase):
    def test_approving_an_item_with_an_open_build_links_it_there_and_opens_nothing(self):
        adapter = TokenScripted()
        home = self.make_channel("Hermes", adapter=adapter)
        self.start(home)

        async def go():
            store = await self.ready(home)
            await self.seed_build(store, topic=TOPIC, agent="Codex")
            await store.refresh()
            buttons = await self.post_card(home)
            approve = _button(buttons, f"Approve #{ISSUE}")
            await home.handle_topic_card_press(approve, ADMIN_ID)
            await self.drain(home)
            self.assertEqual(self.links(home), [TOPIC],
                             "the approved item was not linked in the building topic")
            self.assertEqual(home.bot.created, [],
                             "a new topic was opened although a build was open")
            self.assertFalse(approvals_mod.is_waiting(store, REPO, ISSUE),
                             "the waiting mark was left open after linking")
            self.assertFalse(home.bot.created)

        run(go())

    def test_same_number_in_another_project_does_not_count(self):
        adapter = TokenScripted(
            f"ROUTE: #{ISSUE} new — Login fix | no local builder")
        home = self.make_channel("Hermes", adapter=adapter)
        self.start(home)

        async def go():
            store = await self.ready(home)
            await self.seed_build(store, repo="other/repo", topic=TOPIC, agent="Codex")
            await approvals_mod.mark_waiting(
                store, REPO, ISSUE, ref=f"https://github.com/{REPO}/issues/{ISSUE}",
                kind="issue", title="Fix login", project="app", by="admin:1",
                at=STAMP)
            await approvals_mod.record_approval(store, REPO, ISSUE, by="admin:1")
            await store.refresh()
            await home.state_link.beat(now=self.clock())
            await self.drain(home)
            self.assertEqual(len(home.bot.created), 1,
                             "another project's build blocked the new topic")
            self.assertNotIn(TOPIC, self.links(home))

        run(go())

    def test_no_earlier_work_opens_a_new_topic_as_before(self):
        adapter = TokenScripted(
            f"ROUTE: #{ISSUE} new — Login fix | needs its own topic")
        home = self.make_channel("Hermes", adapter=adapter)
        self.start(home)

        async def go():
            store = await self.ready(home)
            await approvals_mod.mark_waiting(
                store, REPO, ISSUE, ref=f"https://github.com/{REPO}/issues/{ISSUE}",
                kind="issue", title="Fix login", project="app", by="admin:1",
                at=STAMP)
            await approvals_mod.record_approval(store, REPO, ISSUE, by="admin:1")
            await store.refresh()
            await home.state_link.beat(now=self.clock())
            await self.drain(home)
            self.assertEqual(len(home.bot.created), 1, home.bot.created)
            self.assertEqual(len(self.links(home)), 1)
            self.assertNotIn(TOPIC, self.links(home))

        run(go())

    def test_routing_prompt_names_the_existing_builder_topic_and_since(self):
        adapter = TokenScripted(
            f"ROUTE: #{ISSUE} to {TOPIC} | Codex is already building it there")
        home = self.make_channel("Hermes", adapter=adapter)
        self.start(home)

        async def go():
            store = await self.ready(home)
            await self.seed_build(store, topic=TOPIC, agent="Codex", since=SINCE)
            await store.refresh()
            await self.seed_topics(store, linked=False, approved=True)
            await self.mark_waiting(store)
            await store.refresh()
            home._rebuild_router()
            await home.state_link.beat(now=self.clock())
            await self.drain(home)
            self.assertTrue(adapter.seen, "home was not asked for a route")
            prompt = adapter.seen[-1].text
            self.assertIn("Codex", prompt)
            self.assertIn(str(TOPIC), prompt)
            self.assertIn("since", prompt)
            self.assertIn("2027-01-15T08:00:00Z", prompt)
            self.assertIn("default", prompt.lower())
            self.assertEqual(self.links(home), [TOPIC])

        run(go())

    def test_routing_elsewhere_closes_the_earlier_build_and_tells_the_developer(self):
        adapter = TokenScripted(
            f"ROUTE: #{ISSUE} new — Elsewhere | its own topic after all")
        home = self.make_channel("Hermes", adapter=adapter)
        self.start(home)

        async def go():
            store = await self.ready(home)
            await self.seed_build(store, topic=TOPIC, agent="Codex", since=SINCE)
            await store.write(K.held_handoff("Hermes", "hold1"), {
                "id": "hold1", "chat": GROUP, "topic": TOPIC, "peer": "Codex",
                "handle": "codexbot", "text": "@CodexBot: build #12",
                "repo": REPO, "number": ISSUE, "ref": f"#{ISSUE}",
                "reason": "not approved", "by": "Hermes", "at": SINCE})
            await store.refresh()
            await self.seed_topics(store, linked=False, approved=True)
            await self.mark_waiting(store)
            await store.refresh()
            home._rebuild_router()
            await home.state_link.beat(now=self.clock())
            await self.drain(home)
            self.assertEqual(len(home.bot.created), 1, home.bot.created)
            self.assertIsNone(store.read(K.build(REPO, ISSUE)),
                              "the earlier build record stayed open after routing elsewhere")
            self.assertIsNone(store.read(K.held_handoff("Hermes", "hold1")),
                              "the earlier held hand-off stayed after routing elsewhere")
            told = "\n".join(self.sent_texts(home))
            self.assertIn("Codex", told)
            self.assertIn("stop building", told)

        run(go())


class AssignmentBuildCase(BuildRecordCase):
    def test_assigning_the_same_bot_elsewhere_starts_no_second_turn(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            self.start_swarm(tmp)
            self.handoff("Hermes", f"@HermesBot: build {ITEM}.", T1, 101)
            self.assertEqual(len(self.adapters["Hermes"].prompts), 1)
            self.handoff(
                "Hermes",
                f"ASSIGN: @Hermes {ITEM} as developer\n@HermesBot: build {ITEM}",
                T2, 102)
            self.assertEqual(len(self.adapters["Hermes"].prompts), 1,
                             "the same bot started the item again in another topic")
            notice = "\n".join(self.sent_texts("Hermes"))
            self.assertIn("Hermes", notice)
            self.assertIn(str(T1), notice)


if __name__ == "__main__":
    unittest.main()
