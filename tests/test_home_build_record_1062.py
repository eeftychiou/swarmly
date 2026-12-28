"""Acceptance tests for #1062: home checks who already builds an item before routing.

Driven through the approval card, the route beat and the peer start check; the parent run
fails on assertions about the work link and the routing prompt.
"""

from __future__ import annotations

import unittest

from swarmly.state import approvals as approvals_mod
from swarmly.state import keys as K
from types import SimpleNamespace
from swarmly.state.records import Assignment, Link, Topic, now_iso
from swarmly.state.telegram_store import TelegramStore
from swarmly.telegram import handoff_holds
from swarmly.telegram import topic_cards as cards_mod
from swarmly.telegram import home_coordinator as hc
from swarmly.telegram.owed import Row
from tests.test_state_store import FakeIO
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
            calls = []
            original_send = home.send

            async def capture_send(text, **kw):
                calls.append((str(text), kw))
                return await original_send(text, **kw)

            home.send = capture_send
            await home.handle_topic_card_press(approve, ADMIN_ID)
            await self.drain(home)
            topic_notices = [(text, kw) for text, kw in calls
                             if kw.get("thread_id") == TOPIC]
            self.assertTrue(topic_notices, "no notice was sent to the building topic")
            self.assertTrue(all(kw.get("reroute") is False
                                for _text, kw in topic_notices),
                            "a topic notice could reroute to General")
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
            self.assertNotIn("a new topic is the default", prompt)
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
            token = home._topic_token(GROUP, TOPIC)
            row = Row(kind="handoff", item=f"#{ISSUE}", debtor="Codex",
                      owes="an answer", waiting_on="Hermes",
                      opened_by=f"hand-off in {token}", topic=token,
                      created_at=SINCE, updated_at=SINCE)
            home.owed_store().save_all([row])
            await store.refresh()
            home._rebuild_router()
            calls = []
            original_send = home.send

            async def capture_send(text, **kw):
                calls.append((str(text), kw))
                return await original_send(text, **kw)

            home.send = capture_send
            await home.state_link.beat(now=self.clock())
            await self.drain(home)
            self.assertEqual(len(home.bot.created), 1, home.bot.created)
            self.assertIsNone(store.read(K.build(REPO, ISSUE)),
                              "the earlier build record stayed open after routing elsewhere")
            self.assertIsNone(store.read(K.held_handoff("Hermes", "hold1")),
                              "the earlier held hand-off stayed after routing elsewhere")
            closed_row = next((r for r in home.owed_store().load()
                               if r.id == row.id), None)
            self.assertIsNotNone(closed_row)
            self.assertFalse(closed_row.is_open,
                             "the earlier hand-off owed row stayed open")
            stop_calls = [(text, kw) for text, kw in calls
                          if kw.get("thread_id") == TOPIC and "stop building" in text]
            self.assertTrue(stop_calls, "the first developer was not told in its topic")
            self.assertTrue(all(kw.get("reroute") is False for _text, kw in stop_calls),
                            "the stop notice could reroute to General")
            told = "\n".join(self.sent_texts(home))
            self.assertIn("Codex", told)
            self.assertIn("stop building", told)

        run(go())

    def test_rerouting_closes_another_bots_held_handoff(self):
        adapter = TokenScripted(
            f"ROUTE: #{ISSUE} new — Elsewhere | another topic after all")
        home = self.make_channel("Hermes", adapter=adapter)
        self.start(home)

        async def go():
            store = await self.ready(home)
            other = TelegramStore("Claudebot", FakeIO(self.group, "Claudebot"),
                                  clock=self.clock)
            other.CONFIRM_SECONDS = 0.0
            self.group.stores["Claudebot"] = other
            await other.start()
            await other.write(K.held_handoff("Claudebot", "h-other"), {
                "id": "h-other", "chat": GROUP, "topic": TOPIC, "peer": "Codex",
                "handle": "codexbot", "text": "@CodexBot: build #12",
                "repo": REPO, "number": ISSUE, "ref": f"#{ISSUE}",
                "reason": "not approved", "by": "Claudebot", "at": SINCE})
            await store.refresh()
            self.assertIsNotNone(hc.active_build(
                home, home.effective_projects()["app"], REPO, ISSUE))
            await self.seed_topics(store, linked=False, approved=True)
            await self.mark_waiting(store)
            await store.refresh()
            home._rebuild_router()
            await home.state_link.beat(now=self.clock())
            await self.drain(home)
            await store.refresh()
            self.assertIsNotNone(
                store.read(K.held_closed("Claudebot", "h-other")),
                "another coordinator's held hand-off was not closed")
            self.assertIsNone(hc.active_build(
                home, home.effective_projects()["app"], REPO, ISSUE),
                "the closed held hand-off still counts as active work")

        run(go())

    def test_held_handoff_only_delivers_into_its_own_topic(self):
        home = self.make_channel("Hermes", adapter=TokenScripted())
        self.start(home)

        async def go():
            store = await self.ready(home)
            await self.seed_topics(store, linked=False, approved=True)
            await approvals_mod.record_approval(store, REPO, ISSUE, by="admin:1")
            stamp = now_iso()
            link = Link(
                id="L1", provider="github", kind="issue",
                ref=f"https://github.com/{REPO}/issues/{ISSUE}", role="work",
                title=f"#{ISSUE}", status="open", phase="development",
                phase_at=stamp,
                assignees=[Assignment(agent="Codex", role="developer",
                                      assigned_by="admin:1", assigned_at=stamp)],
                added_by="admin:1", added_at=stamp, updated_by="admin:1",
                updated_at=stamp)
            await store.write(K.topic(82), Topic(
                topic_id=82, chat_id=GROUP, title="Elsewhere", status="open",
                opened_by="admin", opened_at=stamp, last_activity=stamp,
                links=[link]).to_dict())
            await store.write(K.held_handoff("Hermes", "h-topic"), {
                "id": "h-topic", "chat": GROUP, "topic": TOPIC, "peer": "Codex",
                "handle": "codexbot", "text": "@CodexBot: build #12",
                "repo": REPO, "number": ISSUE, "ref": f"#{ISSUE}",
                "reason": "held", "by": "Hermes", "at": SINCE})
            await store.refresh()
            self.assertEqual(await handoff_holds.deliver_ready(home, store), 0,
                             "a held hand-off delivered from a newer assignment topic")
            self.assertIsNotNone(store.read(K.held_handoff("Hermes", "h-topic")))
            # Assigning in the held topic itself delivers it once.
            topic = Topic.from_dict(store.read(K.topic(TOPIC)))
            topic.links.append(link)
            await store.write(K.topic(TOPIC), topic.to_dict())
            await store.refresh()
            self.assertEqual(await handoff_holds.deliver_ready(home, store), 1)
            self.assertIsNone(store.read(K.held_handoff("Hermes", "h-topic")))

        run(go())

    def test_unknown_project_topic_does_not_leak(self):
        home = self.make_channel("Hermes", adapter=TokenScripted())
        self.start(home)

        async def go():
            store = await self.ready(home)
            await self.seed_build(store, topic=999, agent="Codex")
            await store.refresh()
            ghost = SimpleNamespace(key="ghost", repo=REPO, topics=[])
            self.assertIsNone(hc.active_build(home, ghost, REPO, ISSUE),
                              "a topic of no known project was accepted")
            self.assertIsNone(hc._topic_in_project(home, ghost, 999, GROUP))

        run(go())

    def test_owed_handoff_fallback_matches_repo(self):
        home = self.make_channel("Hermes", adapter=TokenScripted())
        self.start(home)

        async def go():
            store = await self.ready(home)
            project = home.effective_projects()["app"]
            token = home._topic_token(GROUP, TOPIC)
            other_repo = Row(kind="handoff", item="other/repo#12", debtor="Codex",
                             owes="an answer", waiting_on="Hermes",
                             opened_by="hand-off", topic=token,
                             created_at=SINCE, updated_at=SINCE)
            home.owed_store().save_all([other_repo])
            await store.refresh()
            self.assertIsNone(hc.active_build(home, project, REPO, ISSUE),
                              "another repo's owed hand-off matched this item")
            good = Row(kind="handoff", item=f"#{ISSUE}", debtor="Codex",
                       owes="an answer", waiting_on="Hermes",
                       opened_by="hand-off", topic=token,
                       created_at=SINCE, updated_at=SINCE)
            home.owed_store().save_all([good])
            await store.refresh()
            found = hc.active_build(home, project, REPO, ISSUE)
            self.assertIsNotNone(found, "the project's owed hand-off was not found")
            self.assertEqual(int(found["topic"]), TOPIC)
            self.assertEqual(found["agent"], "Codex")

        run(go())

    def test_only_the_lease_holder_can_write_a_held_closed_tombstone(self):
        home = self.make_channel("Hermes", adapter=TokenScripted())
        self.start(home)

        async def go():
            store = await self.ready(home)
            codex = TelegramStore("Codex", FakeIO(self.group, "Codex"),
                                  clock=self.clock)
            codex.CONFIRM_SECONDS = 0.0
            self.group.stores["Codex"] = codex
            await codex.start()
            denied = await codex.write(K.held_closed("Hermes", "h1"), {
                "by": "Codex", "reason": "forged", "at": 1.0})
            self.assertFalse(denied.applied,
                             "a non-holder bot wrote a held-closed tombstone")
            await store.refresh()
            self.assertIsNone(store.read(K.held_closed("Hermes", "h1")))
            allowed = await store.write(K.held_closed("Hermes", "h1"), {
                "by": "Hermes", "reason": "routed", "at": 1.0})
            self.assertTrue(allowed.applied,
                            "the lease holder could not write the tombstone")

        run(go())
    def test_a_foreign_bots_tombstone_is_ignored_by_readers(self):
        home = self.make_channel("Hermes", adapter=TokenScripted())
        self.start(home)

        class ForgedLog:
            def __init__(self, real):
                self.real = real

            def get(self, key):
                if key.startswith("held-closed/"):
                    return SimpleNamespace(writer="Codex", value={"by": "Codex"},
                                           term=0, pos=1)
                return self.real.get(key)

        class ForgedStore:
            def __init__(self, real):
                self.real = real
                self.log = ForgedLog(real.log)

            def __getattr__(self, name):
                return getattr(self.real, name)

            def read(self, key):
                if key == K.held_closed("Hermes", "h-forged"):
                    return {"by": "Codex", "reason": "forged", "at": 1.0}
                return self.real.read(key)

        async def go():
            store = await self.ready(home)
            project = home.effective_projects()["app"]
            await store.write(K.held_handoff("Hermes", "h-forged"), {
                "id": "h-forged", "chat": GROUP, "topic": TOPIC, "peer": "Codex",
                "handle": "codexbot", "text": "@CodexBot: build #12",
                "repo": REPO, "number": ISSUE, "ref": f"#{ISSUE}",
                "reason": "held", "by": "Hermes", "at": SINCE})
            await store.write(K.held_closed("Hermes", "h-forged"), {
                "by": "Codex", "reason": "forged", "at": 1.0})
            await store.refresh()
            forged = ForgedStore(store)
            old = home.state_link.store
            home.state_link.store = forged
            try:
                found = hc.active_build(home, project, REPO, ISSUE)
                self.assertIsNotNone(
                    found, "a foreign tombstone removed the held hand-off")
                self.assertEqual(found.get("source"), "hand-off")
                self.assertEqual(int(found["topic"]), TOPIC)
                # The held hand-off is still deliverable (approval + assignment in its topic).
                await approvals_mod.record_approval(store, REPO, ISSUE, by="admin:1")
                stamp = now_iso()
                link = Link(
                    id="L1", provider="github", kind="issue",
                    ref=f"https://github.com/{REPO}/issues/{ISSUE}", role="work",
                    title=f"#{ISSUE}", status="open", phase="development",
                    phase_at=stamp,
                    assignees=[Assignment(agent="Codex", role="developer",
                                          assigned_by="admin:1", assigned_at=stamp)],
                    added_by="admin:1", added_at=stamp, updated_by="admin:1",
                    updated_at=stamp)
                topic = Topic.from_dict(store.read(K.topic(TOPIC)))
                topic.links.append(link)
                await store.write(K.topic(TOPIC), topic.to_dict())
                await store.refresh()
                self.assertFalse(handoff_holds.tombstone_trusted(
                    home, forged, "Hermes", "h-forged"))
                self.assertEqual(await handoff_holds.deliver_ready(home, forged), 1,
                                 "a foreign tombstone suppressed delivery")
            finally:
                home.state_link.store = old

        run(go())
    def test_a_coordinator_without_the_lease_can_close_its_own_hold(self):
        home = self.make_channel("Hermes", adapter=TokenScripted())
        self.start(home)

        async def go():
            store = await self.ready(home)
            await store.release_lease()
            await store.refresh()
            self.assertFalse(store.holds_lease())
            await store.write(K.held_handoff("Hermes", "own1"), {
                "id": "own1", "chat": GROUP, "topic": TOPIC, "peer": "Codex",
                "handle": "codexbot", "text": "@CodexBot: build #12",
                "repo": REPO, "number": ISSUE, "ref": f"#{ISSUE}",
                "reason": "held", "by": "Hermes", "at": SINCE})
            project = home.effective_projects()["app"]
            builder = {"topic": TOPIC, "chat": GROUP, "agent": "Codex",
                       "handle": "codexbot", "since": SINCE, "source": "hand-off"}
            await home._close_earlier_build(project, REPO, ISSUE, builder, 82,
                                            reason="closed by its own coordinator")
            await store.refresh()
            self.assertIsNone(store.read(K.held_handoff("Hermes", "own1")),
                              "a non-holder coordinator could not close its own hold")
            self.assertIsNone(store.read(K.held_closed("Hermes", "own1")),
                              "closing its own hold needed a tombstone")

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
