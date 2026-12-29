"""Acceptance tests for #1071: approved steps of one tracking issue share one topic and
follow their order.

Driven through the approval card, home topic, beat and store paths; the parent run fails on
assertions about topics, links, dependency waits and the batched home turn.
"""

from __future__ import annotations

import asyncio
import unittest
from types import SimpleNamespace

from swarmly.state import approvals as approvals_mod
from swarmly.state import keys as K
from swarmly.state.records import Assignment, Topic, now_iso
from swarmly.telegram import topic_cards as cards_mod
from tests.aio import run
from tests.test_home_coordinator_983 import (GROUP, HOME, ISSUE, REPO, TOPIC,
                                             HomeCase, TokenScripted)
from tests.test_telegram_channel import ADMIN_ID
from tests.test_topic_cards import flatten

STAMP = "2026-12-25T00:00:00Z"


class FakeIssues:
    """A small in-memory GitHub repo: issue bodies, labels and states."""

    def __init__(self, issues=None):
        self.issues = {}
        for number, data in (issues or {}).items():
            item = dict(data or {})
            item["number"] = int(number)
            item.setdefault("title", "")
            item.setdefault("body", "")
            item.setdefault("state", "OPEN")
            item.setdefault("labels", [])
            item.setdefault("author", "admin")
            self.issues[int(number)] = item

    def set(self, number, *, title="", body="", state="OPEN", labels=()):
        self.issues[int(number)] = {
            "number": int(number), "title": title, "body": body,
            "state": state, "labels": list(labels), "author": "admin",
        }

    def issue_view(self, repo, number):
        raw = self.issues.get(int(number))
        if raw is None:
            return None
        return SimpleNamespace(**raw)

    def open_issues(self, repo, limit=100):
        return [dict(raw) for raw in self.issues.values()
                if str(raw.get("state") or "OPEN").upper() != "CLOSED"]

    def issues_with_label(self, repo, label, state="all"):
        want = str(label or "").strip().lower()
        out = []
        for raw in self.issues.values():
            if any(str(x).strip().lower() == want for x in raw.get("labels") or ()):
                out.append(SimpleNamespace(**raw))
        return out


def _button(markup, needle):
    for label, data in flatten(markup):
        if needle.lower() in str(label).lower():
            return data
    return None


class TrackingCase(HomeCase):
    async def ready(self, home, *, tracking_issues=None, home_coordination=True):
        store = home.state_link.store
        await store.claim_lease(10 ** 6)
        await self.seed_project(store)
        if not home_coordination:
            rec = dict(store.read(K.project("app")) or {})
            rec["home_coordination"] = False
            await store.write(K.project("app"), rec)
        await store.refresh()
        await store.write(K.topic(HOME), Topic(
            topic_id=HOME, chat_id=GROUP, title="Home", status="open",
            opened_by="admin", opened_at=STAMP, last_activity=STAMP,
            links=[]).to_dict())
        await store.refresh()
        home._rebuild_router()
        home._gh_client = FakeIssues(tracking_issues or {})
        return store

    async def post_card(self, home, items, *, approve_all=False, text=None):
        project = home.effective_projects()["app"]
        await home.post_monitoring_card(
            project=project, kind=cards_mod.APPROVAL, items=list(items),
            text=text or "New GitHub items in app need approval.",
            repo=REPO, chat_id=GROUP, thread_id=HOME)
        markup = home.bot.sent[-1]["reply_markup"]
        if approve_all:
            card = [c for c in home._topic_cards.values()
                    if c.kind == cards_mod.APPROVAL][-1]
            if hasattr(card, "approve_all"):
                card.approve_all = True
                home._save_topic_cards()
                await home._edit_topic_card(card, home._topic_card_text(card))
                markup = home.bot.edits[-1]["reply_markup"]
        return markup

    async def tap(self, home, markup, label, *, user=ADMIN_ID):
        data = _button(markup, label)
        self.assertIsNotNone(data, f"no button {label!r} in {flatten(markup)}")
        return await home.handle_topic_card_press(data, user)

    async def approve_typed(self, home, number, *, message_id=10):
        await home.handle_event(self.admin(
            f"Approve #{number} for review by the swarm", message_id=message_id))
        await self.drain(home)

    def topic_records(self, home):
        store = home.state_link.store
        out = {}
        for key in store.keys("topic/"):
            place = K.topic_of(key)
            if place is None or place[1] is not None:
                continue
            data = store.read(key) or {}
            out[int(place[0])] = data
        return out

    def work_links(self, home, number, *, tid=None):
        out = []
        for place, data in self.topic_records(home).items():
            if tid is not None and place != int(tid):
                continue
            for link in data.get("links") or []:
                if link.get("role") == "work" \
                        and str(link.get("ref") or "").endswith(f"/issues/{number}"):
                    out.append((place, link))
        return out

    def tracking_links(self, home, number):
        out = []
        for place, data in self.topic_records(home).items():
            for link in data.get("links") or []:
                if link.get("role") == "tracking" \
                        and str(link.get("ref") or "").endswith(f"/issues/{number}"):
                    out.append((place, link))
        return out


class TrackingGroupTests(TrackingCase):
    def test_six_steps_of_one_tracking_issue_share_one_topic_each_linked_once(self):
        issues = FakeIssues({100: {
            "title": "Round 100",
            "body": "\n".join(f"- [ ] #{n}" for n in range(101, 107)),
            "labels": []}})
        for n in range(101, 107):
            issues.set(n, title=f"Step {n}", body="")
        adapter = TokenScripted()
        home = self.make_channel("Hermes", adapter=adapter)
        self.start(home)

        async def go():
            store = await self.ready(home, tracking_issues=issues.issues)
            home._gh_client = issues
            markup = await self.post_card(
                home, [f"#{n} Step {n} (issue)" for n in range(101, 107)])
            for n in (105, 101, 104, 102, 106, 103):
                await self.tap(home, markup, f"Approve #{n}")
                await self.drain(home)
            self.assertEqual(len(home.bot.created), 1,
                             f"steps opened {len(home.bot.created)} topics")
            records = self.topic_records(home)
            topic_id = next(place for place in records if place not in (HOME,))
            work = [link for link in records[topic_id].get("links") or []
                    if link.get("role") == "work"]
            self.assertEqual(sorted(
                int(str(link.get("ref")).rsplit("/", 1)[-1]) for link in work),
                list(range(101, 107)))
            self.assertEqual(len(work), 6, work)
            tracking = self.tracking_links(home, 100)
            self.assertEqual(len(tracking), 1, tracking)
            self.assertEqual(tracking[0][0], topic_id)

        run(go())

    def test_last_step_tapped_first_waits_and_starts_after_dependency_closes(self):
        issues = FakeIssues({200: {
            "title": "Round 200",
            "body": "- [ ] #201\n- [ ] #202", "labels": ["tracking"]}})
        issues.set(201, title="First step", body="")
        issues.set(202, title="Last step", body="Depends on: #201")
        adapter = TokenScripted()
        home = self.make_channel("Hermes", adapter=adapter)
        self.start(home)

        async def go():
            store = await self.ready(home, tracking_issues=issues.issues)
            home._gh_client = issues
            # Seed #201 as an open work item in an existing topic, approved.
            await approvals_mod.record_approval(store, REPO, 201, by="admin:1",
                                                source="message")
            await approvals_mod.mark_waiting(store, REPO, 201,
                                             title="First step", project="app",
                                             by="admin:1", at=STAMP)
            await store.refresh()
            await self.approve_typed(home, 201)
            waiting_201 = self.work_links(home, 201)
            self.assertTrue(waiting_201, "setup item #201 was not linked")

            markup = await self.post_card(home, ["#202 Last step (issue)"])
            await self.tap(home, markup, "Approve #202")
            await self.drain(home)
            link = self.work_links(home, 202)[0][1]
            self.assertIn(f"{REPO}#201", link.get("depends_on") or [],
                          f"#202 did not record its dependency: {link}")
            topic_id = self.work_links(home, 202)[0][0]
            items = [text for text in self.sent_texts(home)
                     if "#202" in text and "#201" in text]
            self.assertTrue(items, f"topic does not name the wait: {self.sent_texts(home)}")
            rows_before = [row for row in home.owed_store().load()
                           if row.item == "#202" and row.is_open
                           and "assign or hold" in str(row.owes or "")]
            self.assertEqual(rows_before, [], "waiting #202 opened a start row")
            # Close #201 on the durable record and let the beat release the wait.
            for place, data in list(self.topic_records(home).items()):
                dirty = False
                for lk in data.get("links") or []:
                    if lk.get("role") == "work" \
                            and str(lk.get("ref") or "").endswith("/issues/201"):
                        lk["status"], lk["phase"] = "closed", "done"
                        dirty = True
                if dirty:
                    await store.write(K.topic(int(place)), data)
            await store.refresh()
            # Concurrent release passes (beat + GitHub reconcile) notify/wake once.
            await asyncio.gather(home._release_dependency_waits(),
                                 home._release_dependency_waits())
            await self.drain(home)
            ready = [t for t in self.sent_texts(home)
                     if "is ready" in t and "#202" in t]
            self.assertEqual(len(ready), 1, ready)
            await home.state_link.beat(now=self.clock())
            await self.drain(home)
            ready = [t for t in self.sent_texts(home)
                     if "is ready" in t and "#202" in t]
            self.assertEqual(len(ready), 1, ready)
            link = self.work_links(home, 202)[0][1]
            self.assertEqual(link.get("depends_on") or [], [],
                             "dependency wait was not cleared after #201 closed")
            rows = [row for row in home.owed_store().load()
                    if row.item == "#202" and row.is_open
                    and "assign or hold" in str(row.owes or "")]
            self.assertEqual(len(rows), 1, rows)
            # One coordinator wake in the topic, and a second beat does not repeat it.
            before = len([1 for m in adapter.seen if getattr(m, "context_id", "") == f"tg-{topic_id}"])
            await home._heartbeat_tick(now=self.clock() + 1)
            await self.drain(home)
            after = [m for m in adapter.seen
                     if getattr(m, "context_id", "") == f"tg-{topic_id}"]
            self.assertGreater(len(after), before,
                               "the coordinator was not woken when the dependency closed")
            await home._heartbeat_tick(now=self.clock() + 2)
            await self.drain(home)
            after2 = [m for m in adapter.seen
                      if getattr(m, "context_id", "") == f"tg-{topic_id}"]
            self.assertEqual(len(after2), len(after),
                             "the dependency wake ran twice")

        run(go())

    def test_step_waiting_for_an_unapproved_item_names_it_in_the_topic(self):
        issues = FakeIssues({300: {
            "title": "Round 300",
            "body": "- [ ] #301\n- [ ] #302", "labels": ["tracking"]}})
        issues.set(301, title="Not yet approved", body="")
        issues.set(302, title="Waiting step", body="Depends on: #301")
        adapter = TokenScripted()
        home = self.make_channel("Hermes", adapter=adapter)
        self.start(home)

        async def go():
            await self.ready(home, tracking_issues=issues.issues)
            home._gh_client = issues
            markup = await self.post_card(home, ["#302 Waiting step (issue)"])
            await self.tap(home, markup, "Approve #302")
            await self.drain(home)
            texts = "\n".join(self.sent_texts(home))
            self.assertIn("#301", texts)
            self.assertIn("not approved", texts.lower())
            link = self.work_links(home, 302)[0][1]
            self.assertEqual(link.get("depends_on"), [f"{REPO}#301"])

        run(go())

    def test_two_taps_at_nearly_the_same_moment_open_one_topic(self):
        issues = FakeIssues({400: {
            "title": "Round 400",
            "body": "- [ ] #401\n- [ ] #402", "labels": ["tracking"]}})
        issues.set(401, title="One", body="")
        issues.set(402, title="Two", body="")
        adapter = TokenScripted()
        home = self.make_channel("Hermes", adapter=adapter)
        self.start(home)

        async def go():
            await self.ready(home, tracking_issues=issues.issues)
            home._gh_client = issues
            markup = await self.post_card(
                home, ["#401 One (issue)", "#402 Two (issue)"])
            b1 = _button(markup, "Approve #401")
            b2 = _button(markup, "Approve #402")
            await asyncio.gather(
                home.handle_topic_card_press(b1, ADMIN_ID),
                home.handle_topic_card_press(b2, ADMIN_ID))
            await self.drain(home)
            self.assertEqual(len(home.bot.created), 1, home.bot.created)
            self.assertEqual(len(self.work_links(home, 401)), 1)
            self.assertEqual(len(self.work_links(home, 402)), 1)

        run(go())

    def test_bot_restart_between_taps_still_joins_the_first_topic(self):
        issues = FakeIssues({500: {
            "title": "Round 500",
            "body": "- [ ] #501\n- [ ] #502", "labels": ["tracking"]}})
        issues.set(501, title="One", body="")
        issues.set(502, title="Two", body="")
        adapter = TokenScripted()
        home = self.make_channel("Hermes", adapter=adapter)
        self.start(home)
        restarted = None

        async def go():
            nonlocal restarted
            await self.ready(home, tracking_issues=issues.issues)
            home._gh_client = issues
            markup = await self.post_card(home, ["#501 One (issue)"])
            await self.tap(home, markup, "Approve #501")
            await self.drain(home)
            self.assertEqual(len(home.bot.created), 1)
            restarted = self.make_channel("Hermes", adapter=TokenScripted())
            restarted.state_link.store = home.state_link.store
            restarted.bot = home.bot
            restarted._gh_client = issues
            restarted._rebuild_router()
            await restarted.handle_event(self.admin(
                "Approve #502 for review by the swarm", message_id=22))
            await self.drain(restarted)
            self.assertEqual(len(home.bot.created), 1,
                             "the restart opened a second topic")
            self.assertEqual(len(self.work_links(restarted, 502)), 1)
            self.assertEqual(self.work_links(restarted, 502)[0][0],
                             self.work_links(restarted, 501)[0][0])

        run(go())

    def test_tracking_issue_approved_by_card_is_linked_as_tracking_and_steps_join(self):
        issues = FakeIssues({600: {
            "title": "Round 600",
            "body": "- [ ] #601\n- [ ] #602", "labels": ["tracking"]}})
        issues.set(601, title="One", body="")
        issues.set(602, title="Two", body="")
        adapter = TokenScripted()
        home = self.make_channel("Hermes", adapter=adapter)
        self.start(home)

        async def go():
            await self.ready(home, tracking_issues=issues.issues)
            home._gh_client = issues
            markup = await self.post_card(home, ["#600 Round 600 (issue)"])
            await self.tap(home, markup, "Approve #600")
            await self.drain(home)
            self.assertEqual(len(home.bot.created), 1)
            tracking = self.tracking_links(home, 600)
            self.assertEqual(len(tracking), 1, tracking)
            self.assertEqual(self.work_links(home, 600), [],
                             "the tracking issue itself was linked as work")
            topic_id = tracking[0][0]
            for number, label in ((601, "One"), (602, "Two")):
                await self.approve_typed(home, number)
            self.assertEqual(len(home.bot.created), 1)
            self.assertEqual(self.work_links(home, 601)[0][0], topic_id)
            self.assertEqual(self.work_links(home, 602)[0][0], topic_id)

        run(go())

    def test_part_of_reference_after_2000_characters_is_found(self):
        filler = "background " * 200
        issues = FakeIssues({700: {
            "title": "Round 700", "body": "", "labels": ["tracking"]}})
        # No task list in #700, so only reading Part of #700 after char 2000 can group
        # #701 under it.
        issues.set(701, title="Late reference",
                   body=filler + "\n\nPart of #700")
        adapter = TokenScripted()
        home = self.make_channel("Hermes", adapter=adapter)
        self.start(home)

        async def go():
            await self.ready(home, tracking_issues=issues.issues)
            home._gh_client = issues
            markup = await self.post_card(home, ["#701 Late reference (issue)"])
            await self.tap(home, markup, "Approve #701")
            await self.drain(home)
            self.assertEqual(len(home.bot.created), 1)
            links = self.tracking_links(home, 700)
            self.assertTrue(links, "Part of #700 after char 2000 was not linked")
            self.assertEqual(self.work_links(home, 701)[0][0], links[0][0])

        run(go())

    def test_tracking_task_list_after_2000_characters_is_found(self):
        filler = "background " * 200
        issues = FakeIssues({710: {
            "title": "Round 710", "labels": ["tracking"],
            "body": filler + "\n\n- [ ] #711"}})
        issues.set(711, title="Listed late", body="")
        adapter = TokenScripted()
        home = self.make_channel("Hermes", adapter=adapter)
        self.start(home)

        async def go():
            await self.ready(home, tracking_issues=issues.issues)
            home._gh_client = issues
            markup = await self.post_card(home, ["#711 Listed late (issue)"])
            await self.tap(home, markup, "Approve #711")
            await self.drain(home)
            self.assertEqual(len(home.bot.created), 1)
            links = self.tracking_links(home, 710)
            self.assertTrue(links,
                            "a task list entry after char 2000 was not found")
            self.assertEqual(self.work_links(home, 711)[0][0], links[0][0])

        run(go())

    def test_approve_all_approves_only_the_items_on_the_card(self):
        issues = FakeIssues({800: {
            "title": "Round 800",
            "body": "- [ ] #801\n- [ ] #802", "labels": ["tracking"]}})
        issues.set(801, title="One", body="")
        issues.set(802, title="Two", body="")
        adapter = TokenScripted()
        home = self.make_channel("Hermes", adapter=adapter)
        self.start(home)

        async def go():
            store = await self.ready(home, tracking_issues=issues.issues)
            home._gh_client = issues
            markup = await self.post_card(
                home, ["#801 One (issue)", "#802 Two (issue)"], approve_all=True)
            self.assertIsNotNone(_button(markup, "Approve all"),
                                 f"tracking card has no Approve all: {flatten(markup)}")
            await self.tap(home, markup, "Approve all")
            await self.drain(home)
            self.assertTrue(approvals_mod.is_approved(store, REPO, 801))
            self.assertTrue(approvals_mod.is_approved(store, REPO, 802))
            self.assertEqual(len(self.work_links(home, 801)), 1)
            self.assertEqual(len(self.work_links(home, 802)), 1)
            # An item added to the tracking issue after the card was posted still needs
            # an explicit approval.
            issues.set(803, title="Later", body="")
            tracking = issues.issues[800]
            tracking["body"] = tracking["body"] + "\n- [ ] #803"
            self.assertFalse(approvals_mod.is_approved(store, REPO, 803),
                             "Approve all approved an item not on the card")

        run(go())

    def test_three_unrelated_items_tapped_within_a_minute_lead_to_one_home_turn(self):
        issues = FakeIssues({})
        for n in (901, 902, 903):
            issues.set(n, title=f"Unrelated {n}", body="")
        adapter = TokenScripted(
            "ROUTE: #901 new — Round 9 | shared round\n"
            "ROUTE: #902 new — Round 9 | shared round\n"
            "ROUTE: #903 new — Round 9 | shared round")
        home = self.make_channel("Hermes", adapter=adapter)
        self.start(home)

        async def go():
            await self.ready(home, tracking_issues=issues.issues)
            home._gh_client = issues
            markup = await self.post_card(
                home, ["#901 Unrelated 901 (issue)", "#902 Unrelated 902 (issue)",
                       "#903 Unrelated 903 (issue)"])
            for n in (901, 902, 903):
                await self.tap(home, markup, f"Approve #{n}")
                await self.drain(home)
            self.assertEqual(adapter.seen, [], "home was asked before the taps were quiet")
            await home.state_link.beat(now=self.clock() + 30)
            await self.drain(home)
            self.assertEqual(adapter.seen, [], "home was asked before 60 quiet seconds")
            await home.state_link.beat(now=self.clock() + 61)
            await self.drain(home)
            route_turns = [m for m in adapter.seen
                           if "reply with ONE" in m.text or "Candidate topics" in m.text]
            self.assertEqual(len(route_turns), 1,
                             f"expected one home turn, got {len(route_turns)}: "
                             f"{[(m.context_id, m.text[:80]) for m in adapter.seen]}")
            prompt = adapter.seen[0].text
            for n in (901, 902, 903):
                self.assertIn(f"#{n}", prompt)
            self.assertEqual(len(home.bot.created), 1,
                             "three ROUTE lines naming the same new topic opened "
                             f"{len(home.bot.created)} topics")
            topic_id = home.bot.created and next(
                place for place in self.topic_records(home) if place not in (HOME,))
            for n in (901, 902, 903):
                links = self.work_links(home, n)
                self.assertEqual(len(links), 1, f"#{n} not linked once: {links}")
                self.assertEqual(links[0][0], topic_id)

        run(go())


    def test_three_minute_cap_asks_home_even_with_new_taps_in_between(self):
        issues = FakeIssues({})
        for n in (1501, 1502, 1503, 1504):
            issues.set(n, title=f"Long wait {n}", body="")
        adapter = TokenScripted("NO_REPLY")
        home = self.make_channel("Hermes", adapter=adapter)
        self.start(home)

        async def go():
            await self.ready(home, tracking_issues=issues.issues)
            home._gh_client = issues
            markup = await self.post_card(
                home, [f"#{n} Long wait {n} (issue)"
                       for n in (1501, 1502, 1503, 1504)])
            await self.tap(home, markup, "Approve #1501")
            await self.drain(home)
            await home.state_link.beat(now=self.clock() + 50)
            await self.drain(home)
            self.clock.t += 50
            await self.tap(home, markup, "Approve #1502")
            await self.drain(home)
            await home.state_link.beat(now=self.clock() + 50)
            await self.drain(home)
            self.clock.t += 50
            await self.tap(home, markup, "Approve #1503")
            await self.drain(home)
            await home.state_link.beat(now=self.clock() + 50)
            await self.drain(home)
            self.clock.t += 50
            await self.tap(home, markup, "Approve #1504")
            await self.drain(home)
            # Only 31s since the last tap, but 181s since the first: the cap asks home.
            await home.state_link.beat(now=self.clock() + 31)
            await self.drain(home)
            turns = [m for m in adapter.seen
                     if "reply with ONE" in m.text or "Candidate topics" in m.text]
            self.assertEqual(len(turns), 1,
                             f"expected one capped home turn, got {len(turns)}")
            for n in (1501, 1502, 1503, 1504):
                self.assertIn(f"#{n}", turns[0].text)

        run(go())

    def test_admin_can_start_a_dependency_waiting_item_early_in_its_topic(self):
        issues = FakeIssues({1600: {
            "title": "Round 1600",
            "body": "- [ ] #1601\n- [ ] #1602", "labels": ["tracking"]}})
        issues.set(1601, title="Dependency", body="")
        issues.set(1602, title="Waits", body="Depends on: #1601")
        adapter = TokenScripted()
        home = self.make_channel("Hermes", adapter=adapter)
        self.start(home)

        async def go():
            await self.ready(home, tracking_issues=issues.issues)
            home._gh_client = issues
            markup = await self.post_card(home, ["#1602 Waits (issue)"])
            await self.tap(home, markup, "Approve #1602")
            await self.drain(home)
            links = self.work_links(home, 1602)
            self.assertTrue(links, "#1602 was not linked into its tracking topic")
            tid = links[0][0]
            self.assertEqual(links[0][1].get("depends_on"), [f"{REPO}#1601"])
            await home.handle_event(self.admin("start #1602 now", thread_id=tid,
                                               message_id=55))
            await self.drain(home)
            link = self.work_links(home, 1602)[0][1]
            self.assertEqual(link.get("depends_on") or [], [],
                             "the admin's early start did not clear the dependency wait")
            rows = [row for row in home.owed_store().load()
                    if row.item == "#1602" and row.is_open
                    and "assign or hold" in str(row.owes or "")]
            self.assertEqual(len(rows), 1, rows)

        run(go())

    def test_circular_and_unreadable_depends_on_are_reported_not_silent(self):
        issues = FakeIssues({1300: {
            "title": "Round 1300",
            "body": "- [ ] #1301\n- [ ] #1311\n- [ ] #1321",
            "labels": ["tracking"]}})
        issues.set(1301, title="Circular A", body="Depends on: #1311")
        issues.set(1311, title="Circular B", body="Depends on: #1301")
        issues.set(1321, title="Unreadable", body="Depends on: soon")
        adapter = TokenScripted()
        home = self.make_channel("Hermes", adapter=adapter)
        self.start(home)

        async def go():
            await self.ready(home, tracking_issues=issues.issues)
            home._gh_client = issues
            markup = await self.post_card(
                home, ["#1301 Circular A (issue)", "#1321 Unreadable (issue)"])
            await self.tap(home, markup, "Approve #1301")
            await self.drain(home)
            texts = "\n".join(self.sent_texts(home))
            self.assertIn("circular", texts.lower())
            circular_link = self.work_links(home, 1301)[0][1]
            self.assertIn("circular", str(circular_link.get("deps_error") or "").lower())
            await self.tap(home, markup, "Approve #1321")
            await self.drain(home)
            texts = "\n".join(self.sent_texts(home))
            self.assertIn("could not read depends on", texts.lower())
            unreadable = self.work_links(home, 1321)[0][1]
            self.assertIn("could not read", str(unreadable.get("deps_error") or "").lower())
            rows = [row for row in home.owed_store().load()
                    if row.item in ("#1301", "#1321") and row.is_open
                    and "assign or hold" in str(row.owes or "")]
            self.assertEqual(rows, [], "a dependency-problem item started silently")

        run(go())

    def test_tracking_topic_too_full_asks_home_and_shows_the_reason(self):
        issues = FakeIssues({1700: {
            "title": "Round 1700",
            "body": "- [ ] #1701\n- [ ] #1702\n- [ ] #1703\n- [ ] #1704",
            "labels": ["tracking"]}})
        for n in (1701, 1702, 1703, 1704):
            issues.set(n, title=f"Step {n}", body="")
        adapter = TokenScripted("NO_REPLY")
        home = self.make_channel("Hermes", adapter=adapter)
        self.start(home)

        async def go():
            store = await self.ready(home, tracking_issues=issues.issues)
            home._gh_client = issues
            # Approve and assign three steps in the tracking topic so it counts as full.
            for n in (1701, 1702, 1703):
                await self.approve_typed(home, n)
            first = self.work_links(home, 1701)
            self.assertTrue(first, "#1701 was not linked into a tracking topic")
            tid = first[0][0]
            for n in (1701, 1702, 1703):
                await approvals_mod.record_approval(store, REPO, n, by="admin:1",
                                                    source="message")
            await store.refresh()
            # Mark the three open work links as assigned (being worked).
            data = store.read(K.topic(tid)) or {}
            stamp = now_iso()
            for link in data.get("links") or []:
                if link.get("role") == "work":
                    link["assignees"] = [Assignment(
                        agent="Codex", role="developer", assigned_by="admin:1",
                        assigned_at=stamp).to_dict()]
            await store.write(K.topic(tid), data)
            await store.refresh()
            markup = await self.post_card(home, ["#1704 Step 1704 (issue)"])
            self.clock.t += 1
            await self.tap(home, markup, "Approve #1704")
            await self.drain(home)
            await home.state_link.beat(now=self.clock() + 61)
            await self.drain(home)
            turns = [m for m in adapter.seen
                     if "reply with ONE" in m.text or "Candidate topics" in m.text]
            self.assertEqual(len(turns), 1, f"home was not asked: {len(turns)}")
            self.assertIn("tracking topic", turns[0].text.lower())
            self.assertIn("3 working items", turns[0].text)

        run(go())

    def test_home_silent_for_ten_minutes_tracking_steps_still_share_one_topic(self):
        issues = FakeIssues({1000: {
            "title": "Round 1000",
            "body": "- [ ] #1001\n- [ ] #1002", "labels": ["tracking"]}})
        issues.set(1001, title="One", body="")
        issues.set(1002, title="Two", body="")
        adapter = TokenScripted("NO_REPLY")
        home = self.make_channel("Hermes", adapter=adapter)
        self.start(home)

        async def go():
            await self.ready(home, tracking_issues=issues.issues)
            home._gh_client = issues
            for n in (1001, 1002):
                await self.approve_typed(home, n)
            self.assertEqual(len(home.bot.created), 1)
            self.assertFalse(any("reply with ONE" in m.text or "Candidate topics" in m.text
                                 for m in adapter.seen), "a tracking step asked home")
            await home.state_link.beat(now=self.clock() + 601)
            await self.drain(home)
            self.assertEqual(len(home.bot.created), 1)
            self.assertEqual(self.work_links(home, 1001)[0][0],
                             self.work_links(home, 1002)[0][0])

        run(go())

    def test_item_already_being_built_stays_where_it_is(self):
        issues = FakeIssues({1100: {
            "title": "Round 1100",
            "body": "- [ ] #1101", "labels": ["tracking"]}})
        issues.set(1101, title="Building", body="")
        adapter = TokenScripted()
        home = self.make_channel("Hermes", adapter=adapter)
        self.start(home)

        async def go():
            store = await self.ready(home, tracking_issues=issues.issues)
            home._gh_client = issues
            # Existing work topic TOPIC with an active build record for #1101.
            await store.write(K.topic(TOPIC), Topic(
                topic_id=TOPIC, chat_id=GROUP, title="Built here", status="open",
                opened_by="admin", opened_at=STAMP, last_activity=STAMP,
                links=[]).to_dict())
            await store.write(K.build(REPO, 1101), {
                "repo": REPO, "number": 1101, "agent": "Codex", "chat": GROUP,
                "topic": TOPIC, "since": self.clock(), "claim": "c-1101"})
            await store.refresh()
            home._rebuild_router()
            markup = await self.post_card(home, ["#1101 Building (issue)"])
            await self.tap(home, markup, "Approve #1101")
            await self.drain(home)
            self.assertEqual(home.bot.created, [],
                             "tracking grouping moved an item being built")
            links = self.work_links(home, 1101)
            self.assertEqual([place for place, _link in links], [TOPIC])

        run(go())

    def test_no_home_coordinator_fallback_keeps_the_dependency_wait(self):
        issues = FakeIssues({})
        issues.set(2001, title="Dependency", body="")
        issues.set(2002, title="Needs dep", body="Depends on: #2001")
        adapter = TokenScripted()
        home = self.make_channel("Hermes", adapter=adapter)
        self.start(home)

        async def go():
            await self.ready(home, tracking_issues=issues.issues)
            home._gh_client = issues
            home.routing_coordinator = lambda *_a: ""
            markup = await self.post_card(home, ["#2002 Needs dep (issue)"])
            await self.tap(home, markup, "Approve #2002")
            await self.drain(home)
            links = self.work_links(home, 2002)
            self.assertTrue(links, "the fallback did not open a topic")
            self.assertEqual(links[0][1].get("depends_on"), [f"{REPO}#2001"],
                             "fallback topic start skipped Depends on:")
            texts = "\n".join(self.sent_texts(home))
            self.assertIn("#2001", texts)
            self.assertIn("not approved", texts.lower())
            rows = [row for row in home.owed_store().load()
                    if row.item == "#2002" and row.is_open
                    and "assign or hold" in str(row.owes or "")]
            self.assertEqual(rows, [], "fallback topic started a waiting item")

        run(go())

    def test_no_home_thread_fallback_keeps_the_dependency_wait(self):
        issues = FakeIssues({})
        issues.set(2011, title="Dependency", body="")
        issues.set(2012, title="Needs dep", body="Depends on: #2011")
        adapter = TokenScripted()
        home = self.make_channel("Hermes", adapter=adapter)
        self.start(home)

        async def go():
            store = await self.ready(home, tracking_issues=issues.issues)
            home._gh_client = issues
            rec = dict(store.read(K.project("app")) or {})
            rec["home_topic"] = None
            await store.write(K.project("app"), rec)
            await store.refresh()
            home._rebuild_router()
            await approvals_mod.record_approval(store, REPO, 2012, by="admin:1",
                                                source="message")
            await approvals_mod.mark_waiting(
                store, REPO, 2012, ref=f"https://github.com/{REPO}/issues/2012",
                kind="issue", title="Needs dep", project="app", by="admin:1",
                at=STAMP)
            await store.refresh()
            await home.state_link.beat(now=self.clock())
            await self.drain(home)
            links = self.work_links(home, 2012)
            self.assertTrue(links, "the no-home-thread fallback did not open a topic")
            self.assertEqual(links[0][1].get("depends_on"), [f"{REPO}#2011"],
                             "no-home-thread fallback skipped Depends on:")
            rows = [row for row in home.owed_store().load()
                    if row.item == "#2012" and row.is_open
                    and "assign or hold" in str(row.owes or "")]
            self.assertEqual(rows, [], "no-home-thread fallback started a waiting item")

        run(go())

    def test_timeout_fallback_keeps_the_dependency_wait(self):
        issues = FakeIssues({})
        issues.set(2021, title="Dependency", body="")
        issues.set(2022, title="Needs dep", body="Depends on: #2021")
        adapter = TokenScripted("NO_REPLY")
        home = self.make_channel("Hermes", adapter=adapter)
        self.start(home)

        async def go():
            await self.ready(home, tracking_issues=issues.issues)
            home._gh_client = issues
            markup = await self.post_card(home, ["#2022 Needs dep (issue)"])
            await self.tap(home, markup, "Approve #2022")
            await self.drain(home)
            await home.state_link.beat(now=self.clock())
            await self.drain(home)
            self.clock.t += 601
            await home.state_link.beat(now=self.clock())
            await self.drain(home)
            links = self.work_links(home, 2022)
            self.assertTrue(links, "the timeout fallback did not open a topic")
            self.assertEqual(links[0][1].get("depends_on"), [f"{REPO}#2021"],
                             "timeout fallback skipped Depends on:")
            rows = [row for row in home.owed_store().load()
                    if row.item == "#2022" and row.is_open
                    and "assign or hold" in str(row.owes or "")]
            self.assertEqual(rows, [], "timeout fallback started a waiting item")

        run(go())

    def test_home_coordination_off_changes_nothing(self):
        issues = FakeIssues({1200: {
            "title": "Round 1200",
            "body": "- [ ] #1201", "labels": ["tracking"]}})
        issues.set(1201, title="Step", body="")
        adapter = TokenScripted()
        home = self.make_channel("Hermes", adapter=adapter)
        self.start(home)

        async def go():
            store = await self.ready(home, tracking_issues=issues.issues,
                                     home_coordination=False)
            home._gh_client = issues
            markup = await self.post_card(
                home, ["#1201 Step (issue)"], approve_all=True)
            self.assertIsNone(_button(markup, "Approve all"),
                              "Approve all appeared with home_coordination off")
            await self.tap(home, markup, "Approve #1201")
            await self.drain(home)
            self.assertEqual(home.bot.created, [],
                             "tracking grouping ran with home_coordination off")
            self.assertEqual(self.tracking_links(home, 1200), [],
                             "a tracking link was added with home_coordination off")
            self.assertTrue(approvals_mod.is_approved(store, REPO, 1201))

        run(go())


class WatcherTrackingCardTests(TrackingCase):
    def test_watcher_marks_a_tracking_card_approve_all_and_other_cards_do_not(self):
        import tempfile
        from tests.test_issue_approval_cards_971 import make_env

        async def go():
            with tempfile.TemporaryDirectory() as tmp:
                channel, watcher, client, adapter, _group = await make_env(tmp)
                project = channel.effective_projects()["app"]
                project.home_coordination = True
                project.home_topic = TOPIC
                await watcher.poll_once()
                client.issues = [
                    {"number": 901, "title": "Tracking round", "body": "- [ ] #902",
                     "author": {"login": "someone"},
                     "labels": [{"name": "tracking"}],
                     "url": f"https://github.com/{REPO}/issues/901"},
                    {"number": 902, "title": "Step", "body": "",
                     "author": {"login": "someone"}, "labels": [],
                     "url": f"https://github.com/{REPO}/issues/902"},
                ]
                await watcher.poll_once()
                card = channel.bot.sent[-1]
                labels = [label for label, _data in flatten(card["reply_markup"])]
                self.assertIn("Approve all", labels, labels)

                # A card with no tracking issue has no Approve all.
                client.issues = [
                    {"number": 910, "title": "Plain", "body": "",
                     "author": {"login": "someone"}, "labels": [],
                     "url": f"https://github.com/{REPO}/issues/910"},
                ]
                await watcher.poll_once()
                plain = channel.bot.sent[-1]
                labels = [label for label, _data in flatten(plain["reply_markup"])]
                self.assertNotIn("Approve all", labels, labels)

        run(go())


if __name__ == "__main__":
    unittest.main()
