"""Acceptance tests for #1036: an approved issue routed to an existing topic is started.

The replay is the #1026/#1025 case: an issue was routed to a topic that already existed, the
waiting mark was cleared and nothing woke or owned the item until the admin asked hours later.
The tests drive the public route/card/beat/report paths and fail on the parent commit on
assertions, not imports.
"""

from __future__ import annotations

import time
import unittest

from swarmly.state import approvals as approvals_mod
from swarmly.state import keys as K
from swarmly.state.records import Assignment, Link, Topic, now_iso
from swarmly.state.links import parse_lines, parse_lines_with_refusals
from swarmly.telegram import home_coordinator as hc
from swarmly.telegram import topic_filter, webui
from swarmly.telegram.adapters import EchoAdapter
from swarmly.telegram.adapters.base import AdapterReply
from tests.aio import run
from tests.test_home_coordinator_983 import GROUP, HOME, REPO, HomeCase
from tests.test_telegram_channel import ADMIN_ID
from tests.test_topic_cards import flatten

TOPIC = 81
ISSUE = 1026
EARLIER = 1025


class Recorder(EchoAdapter):
    """A runtime that records (context_id, prompt) and answers from a script."""

    def __init__(self, *replies, alias="Hermes"):
        super().__init__(alias)
        self.replies = list(replies)
        self.seen = []

    async def respond(self, message):
        self.seen.append((getattr(message, "context_id", None), message.text or ""))
        text = self.replies.pop(0) if self.replies else "NO_REPLY"
        return AdapterReply(text=text, ok=True, meta={"input_tokens": 1000})


def work_link(number, *, phase="development", status="open", assignees=(),
              blocked_on=None, title=None):
    stamp = now_iso()
    link = Link(
        id=f"L{number}", provider="github", kind="issue",
        ref=f"https://github.com/{REPO}/issues/{number}", role="work",
        title=title or f"#{number} work", status=status, phase=phase, phase_at=stamp,
        blocked_on=blocked_on,
        assignees=[Assignment(agent=a, role="developer", assigned_by="admin:1",
                              assigned_at=stamp) for a in assignees],
        added_by="admin:1", added_at=stamp, updated_by="admin:1", updated_at=stamp,
    )
    return link.to_dict()


class RoutedStartCase(HomeCase):
    async def seed_open_topic(self, store, tid, title, links=()):
        stamp = now_iso()
        topic = Topic(topic_id=tid, chat_id=GROUP, title=title, status="open",
                      opened_by="admin", opened_at=stamp, last_activity=stamp,
                      links=[Link.from_dict(item) for item in links])
        await store.write(K.topic(tid), topic.to_dict())
        await store.refresh()

    async def ready(self, home, *, topic_links=()):
        store = home.state_link.store
        await store.claim_lease(10 ** 6)
        await self.seed_project(store)
        await self.seed_open_topic(store, HOME, "Home")
        await self.seed_open_topic(store, TOPIC, "Login fixes", topic_links)
        home._rebuild_router()
        home.topics.remember(GROUP, HOME, "Home")
        home.topics.remember(GROUP, TOPIC, "Login fixes")
        return store

    async def waiting(self, store, number, title):
        await self.mark_waiting(store, number, title=title)

    def work_topics(self, channel, number):
        store = channel.state_link.store
        out = []
        for key in store.keys("topic/"):
            place = K.topic_of(key)
            if place is None or place[1] is not None:
                continue
            data = store.read(key) or {}
            for link in data.get("links") or []:
                if link.get("role") == "work" \
                        and (link.get("status") or "open") == "open" \
                        and str(link.get("ref") or "").endswith(f"/issues/{number}"):
                    if place[0] not in out:
                        out.append(place[0])
        return out

    def start_rows(self, channel, tid, number=ISSUE, *, open_only=False):
        item = f"#{number}"
        token = f"tg-{int(tid)}"
        rows = []
        for row in channel.owed_store().load():
            if row.item != item or str(row.topic or "") != token:
                continue
            if row.kind != "progress":
                continue
            if str(row.debtor or "").lower() != "hermes":
                continue
            if "assign or hold" not in str(row.owes or "").lower():
                continue
            if open_only and not row.is_open:
                continue
            rows.append(row)
        return rows

    @staticmethod
    def turns_in(adapter, tid):
        token = f"tg-{int(tid)}"
        return [text for ctx, text in adapter.seen if ctx == token]

    def button(self, markup, needle):
        for label, data in flatten(markup):
            if needle.lower() in str(label).lower():
                return data
        return None


class RouteToExistingTopicTests(RoutedStartCase):
    def test_replay_1026_routed_to_1025_topic_seconds_after_it_opened(self):
        adapter = Recorder(f"ROUTE: #{EARLIER} new — Login fixes | its own topic")
        home = self.make_channel("Hermes", adapter=adapter)
        self.start(home)

        async def go():
            store = await self.ready(home)
            await self.waiting(store, EARLIER, "Login fixes")
            # 1) #1025 opens its own topic.
            await home.state_link.beat(now=self.clock())
            await self.drain(home)
            opened = self.work_topics(home, EARLIER)
            self.assertEqual(len(opened), 1, opened)
            tid = opened[0]
            self.assertNotIn(tid, (HOME, TOPIC))

            # 2) Seconds later #1026 is approved and routed to that same topic.
            await self.waiting(store, ISSUE, "Billing login")
            adapter.replies = [f"ROUTE: #{ISSUE} to {tid} | same login code"]
            await home.state_link.beat(now=self.clock() + 1)
            await self.drain(home)
            self.assertEqual(self.work_topics(home, ISSUE), [tid],
                             "#1026 was not routed to #1025's topic")
            self.assertFalse(approvals_mod.is_waiting(store, REPO, ISSUE))
            rows = self.start_rows(home, tid)
            self.assertEqual(len(rows), 1,
                             f"no coordinator 'assign or hold' row: {rows}")
            self.assertIn(f"#{ISSUE}", rows[0].owes)
            self.assertTrue(rows[0].is_open)

            # 3) A turn already running in the topic holds the wake; it follows that turn
            # instead of being lost, and starts exactly one coordinator turn with the brief.
            adapter.replies = [f"ASSIGN: @Codex #{ISSUE} as developer"]
            before = len(self.turns_in(adapter, tid))
            home._busy_since[(GROUP, tid)] = self.clock()
            await home._heartbeat_tick(now=self.clock() + 1)
            await self.drain(home)
            self.assertEqual(len(self.turns_in(adapter, tid)), before,
                             "the wake did not wait for the running turn")
            self.assertTrue(self.start_rows(home, tid, open_only=True))
            home._busy_since.pop((GROUP, tid), None)
            await home._heartbeat_tick(now=self.clock() + 2)
            await self.drain(home)
            after = self.turns_in(adapter, tid)
            self.assertEqual(len(after), before + 1,
                             f"expected one wake turn, got {len(after) - before}")
            brief = after[-1]
            self.assertIn(f"#{ISSUE}", brief)
            self.assertIn("Billing login", brief)
            self.assertIn(f"/issues/{ISSUE}", brief)
            self.assertIn("assign or hold", brief.lower())

            self.assertEqual(self.start_rows(home, tid, open_only=True), [],
                             "the assignment did not close the row")
            # 4) Another beat does not run it twice.
            await home._heartbeat_tick(now=self.clock() + 3)
            await self.drain(home)
            self.assertEqual(len(self.turns_in(adapter, tid)), before + 1,
                             "the wake turn ran twice")
            self.assertEqual(self.start_rows(home, tid, open_only=True), [],
                             "the assign-or-hold row stayed open after assignment")
            assigned = next(item for item in
                            (store.read(K.topic(tid)) or {}).get("links") or []
                            if str(item.get("ref") or "").endswith(f"/issues/{ISSUE}"))
            self.assertEqual([a.get("agent") for a in assigned.get("assignees") or []],
                             ["Codex"])

        run(go())

    def test_row_is_written_before_the_waiting_mark_is_cleared(self):
        adapter = Recorder()
        home = self.make_channel("Hermes", adapter=adapter)
        self.start(home)
        seen = []
        original = approvals_mod.clear_waiting

        async def spy(store, repo, number):
            if int(number) == ISSUE:
                seen.append(len(self.start_rows(home, TOPIC, open_only=True)))
            return await original(store, repo, number)

        async def go():
            store = await self.ready(home)
            await self.waiting(store, ISSUE, "Billing login")
            adapter.replies = [f"ROUTE: #{ISSUE} to {TOPIC} | related"]
            approvals_mod.clear_waiting = spy
            try:
                await home.state_link.beat(now=self.clock())
                await self.drain(home)
            finally:
                approvals_mod.clear_waiting = original
            self.assertTrue(seen, "the route never cleared the waiting mark")
            self.assertTrue(all(count >= 1 for count in seen),
                            f"waiting was cleared with no owed row: {seen}")
            self.assertFalse(approvals_mod.is_waiting(store, REPO, ISSUE))
            self.assertEqual(len(self.start_rows(home, TOPIC)), 1)

        run(go())

    def test_withdrawn_approval_closes_the_row_without_waking(self):
        adapter = Recorder()
        home = self.make_channel("Hermes", adapter=adapter)
        self.start(home)

        async def go():
            store = await self.ready(home)
            await self.waiting(store, ISSUE, "Billing login")
            adapter.replies = [f"ROUTE: #{ISSUE} to {TOPIC} | related"]
            await home.state_link.beat(now=self.clock())
            await self.drain(home)
            self.assertEqual(len(self.start_rows(home, TOPIC, open_only=True)), 1)
            await approvals_mod.record_denial(store, REPO, ISSUE, by="admin:1",
                                              source="card")
            await store.refresh()
            await home._heartbeat_tick(now=self.clock() + 1)
            await self.drain(home)
            self.assertEqual(self.start_rows(home, TOPIC, open_only=True), [],
                             "withdrawn approval did not close the row")
            self.assertEqual(self.turns_in(adapter, TOPIC), [],
                             "withdrawn approval still woke the coordinator")

        run(go())

    def test_restart_wakes_once_and_a_second_restart_does_not_wake_again(self):
        adapter = Recorder()
        home = self.make_channel("Hermes", adapter=adapter)
        self.start(home)

        async def go():
            store = await self.ready(home)
            await self.waiting(store, ISSUE, "Billing login")
            adapter.replies = [f"ROUTE: #{ISSUE} to {TOPIC} | related"]
            await home.state_link.beat(now=self.clock())
            await self.drain(home)
            self.assertEqual(len(self.start_rows(home, TOPIC, open_only=True)), 1)

            restarted_adapter = Recorder(alias="Hermes")
            restarted = self.make_channel("Hermes", adapter=restarted_adapter)
            restarted.state_link.store = store
            restarted._rebuild_router()
            restarted.topics.remember(GROUP, HOME, "Home")
            restarted.topics.remember(GROUP, TOPIC, "Login fixes")
            self.assertEqual(len(self.start_rows(restarted, TOPIC, open_only=True)), 1,
                             "the owed row did not survive a restart")
            await restarted._heartbeat_tick(now=self.clock() + 1)
            await self.drain(restarted)
            turns = self.turns_in(restarted_adapter, TOPIC)
            self.assertEqual(len(turns), 1, turns)
            self.assertIn(f"#{ISSUE}", turns[0])
            self.assertIn("assign or hold", turns[0].lower())

            again_adapter = Recorder(alias="Hermes")
            again = self.make_channel("Hermes", adapter=again_adapter)
            again.state_link.store = store
            again._rebuild_router()
            again.topics.remember(GROUP, HOME, "Home")
            again.topics.remember(GROUP, TOPIC, "Login fixes")
            await again._heartbeat_tick(now=self.clock() + 2)
            await self.drain(again)
            self.assertEqual(self.turns_in(again_adapter, TOPIC), [],
                             "a restart ran the already-started wake twice")

        run(go())

    def test_coordinator_change_adopts_and_wakes_the_row_once(self):
        adapter = Recorder()
        home = self.make_channel("Hermes", adapter=adapter)
        self.start(home)

        async def go():
            store = await self.ready(home)
            await self.waiting(store, ISSUE, "Billing login")
            adapter.replies = [f"ROUTE: #{ISSUE} to {TOPIC} | related"]
            await home.state_link.beat(now=self.clock())
            await self.drain(home)
            self.assertEqual(len(self.start_rows(home, TOPIC, open_only=True)), 1)

            codex_adapter = Recorder(alias="Codex")
            codex = self.make_channel("Codex", role="developer", adapter=codex_adapter)
            codex.state_link.store = store
            codex._rebuild_router()
            codex.topics.remember(GROUP, HOME, "Home")
            codex.topics.remember(GROUP, TOPIC, "Login fixes")
            codex.is_coordinator = lambda *a, **k: True
            codex.owed_item_reader = lambda _repo, _label: "open"
            codex._set_former_coordinator("Hermes", takeover_at=time.time() + 5)
            await codex._heartbeat_tick(now=self.clock() + 1)
            await self.drain(codex)
            turns = self.turns_in(codex_adapter, TOPIC)
            self.assertEqual(len(turns), 1, turns)
            self.assertIn(f"#{ISSUE}", turns[0])
            self.assertIn("assign or hold", turns[0].lower())
            await codex._heartbeat_tick(now=self.clock() + 2)
            await self.drain(codex)
            self.assertEqual(len(self.turns_in(codex_adapter, TOPIC)), 1,
                             "the adopted wake ran twice")

        run(go())

    def test_non_coordinator_does_not_close_another_bots_start_row(self):
        adapter = Recorder()
        home = self.make_channel("Hermes", adapter=adapter)
        self.start(home)

        async def go():
            store = await self.ready(home)
            await self.waiting(store, ISSUE, "Billing login")
            adapter.replies = [f"ROUTE: #{ISSUE} to {TOPIC} | related"]
            await home.state_link.beat(now=self.clock())
            await self.drain(home)
            self.assertEqual(len(self.start_rows(home, TOPIC, open_only=True)), 1)
            # The closing fact (assigned) is true in the shared topic record.
            data = store.read(K.topic(TOPIC))
            data["links"] = [work_link(ISSUE, assignees=("Codex",))]
            await store.write(K.topic(TOPIC), data)
            await store.refresh()
            peer_adapter = Recorder(alias="Codex")
            peer = self.make_channel("Codex", role="developer", adapter=peer_adapter)
            peer.state_link.store = store
            peer._rebuild_router()
            peer.topics.remember(GROUP, HOME, "Home")
            peer.topics.remember(GROUP, TOPIC, "Login fixes")
            peer.is_coordinator = lambda *a, **k: False
            done = peer.owed_settle_start_rows(now=self.clock() + 1)
            self.assertEqual(done, [], f"non-coordinator closed the row: {done}")
            self.assertEqual(len(self.start_rows(peer, TOPIC, open_only=True)), 1,
                             "a non-coordinator closed the coordinator's start row")
            # Positive control: the coordinator (this bot) may close it.
            peer.is_coordinator = lambda *a, **k: True
            done = peer.owed_settle_start_rows(now=self.clock() + 2)
            self.assertTrue(done, "the coordinator's settle did not close the row")
            self.assertEqual(self.start_rows(peer, TOPIC, open_only=True), [])

        run(go())

    def test_unreadable_approval_closes_the_start_row(self):
        adapter = Recorder()
        home = self.make_channel("Hermes", adapter=adapter)
        self.start(home)

        async def go():
            store = await self.ready(home)
            await self.waiting(store, ISSUE, "Billing login")
            adapter.replies = [f"ROUTE: #{ISSUE} to {TOPIC} | related"]
            await home.state_link.beat(now=self.clock())
            await self.drain(home)
            self.assertEqual(len(self.start_rows(home, TOPIC, open_only=True)), 1)
            original = approvals_mod.is_approved

            def unreadable(*_args, **_kwargs):
                raise RuntimeError("approval store unreadable")

            approvals_mod.is_approved = unreadable
            try:
                done = home.owed_settle_start_rows(now=self.clock() + 1)
            finally:
                approvals_mod.is_approved = original
            self.assertTrue(done, "an unreadable approval did not close the row")
            self.assertEqual(self.start_rows(home, TOPIC, open_only=True), [],
                             "an unreadable approval left the start row open")

        run(go())

    def test_admin_pick_of_existing_topic_also_owns_and_wakes_it(self):
        adapter = Recorder()
        home = self.make_channel("Hermes", adapter=adapter)
        self.start(home)

        async def go():
            store = await self.ready(home)
            project = home.effective_projects()["app"]
            await home.post_monitoring_card(
                project=project, kind="approval",
                items=[f"#{ISSUE} Billing login (issue)"],
                text="New GitHub items need approval.", repo=REPO,
                chat_id=GROUP, thread_id=HOME)
            sent = home.bot.sent[-1]
            choose = self.button(sent["reply_markup"], f"Choose topic #{ISSUE}")
            self.assertIsNotNone(choose, sent.get("reply_markup"))
            await home.handle_topic_card_press(choose, ADMIN_ID)
            await self.drain(home)
            picker = home.bot.sent[-1]
            target = self.button(picker["reply_markup"], "Login fixes")
            self.assertIsNotNone(target, picker.get("reply_markup"))
            await home.handle_topic_card_press(target, ADMIN_ID)
            await self.drain(home)
            self.assertEqual(self.work_topics(home, ISSUE), [TOPIC])
            self.assertFalse(approvals_mod.is_waiting(store, REPO, ISSUE))
            rows = self.start_rows(home, TOPIC)
            self.assertEqual(len(rows), 1, "admin's pick opened no assign-or-hold row")
            await home._heartbeat_tick(now=self.clock() + 1)
            await self.drain(home)
            turns = self.turns_in(adapter, TOPIC)
            self.assertEqual(len(turns), 1, turns)
            self.assertIn(f"#{ISSUE}", turns[0])
            self.assertIn("assign or hold", turns[0].lower())

        run(go())

    def test_held_item_closes_nothing_to_start_and_never_wakes(self):
        # An item held with a reason before the wake: the fact closes the row and it must
        # start no coordinator turn at all.
        adapter = Recorder()
        home = self.make_channel("Hermes", adapter=adapter)
        self.start(home)

        async def go():
            store = await self.ready(home)
            await self.waiting(store, ISSUE, "Held work")
            adapter.replies = [f"ROUTE: #{ISSUE} to {TOPIC} | related"]
            await home.state_link.beat(now=self.clock())
            await self.drain(home)
            rows = self.start_rows(home, TOPIC)
            self.assertEqual(len(rows), 1)
            # Something (e.g. #1028 slice 2's hold) marks the item held with a reason before
            # the coordinator is woken.
            data = store.read(K.topic(TOPIC))
            for link in data.get("links") or []:
                if str(link.get("ref") or "").endswith(f"/issues/{ISSUE}"):
                    link["phase"] = "blocked"
                    link["blocked_on"] = f"waits for #{EARLIER}"
            await store.write(K.topic(TOPIC), data)
            await store.refresh()
            await home._heartbeat_tick(now=self.clock() + 1)
            await self.drain(home)
            self.assertEqual(self.start_rows(home, TOPIC, open_only=True), [],
                             "a held item's row stayed open")
            self.assertEqual(self.turns_in(adapter, TOPIC), [],
                             "a held item started a coordinator turn")

        run(go())

    def test_coordinator_hold_with_reason_closes_the_row_and_stops_the_ladder(self):
        adapter = Recorder()
        home = self.make_channel("Hermes", adapter=adapter)
        self.start(home)

        async def go():
            store = await self.ready(home)
            await self.waiting(store, ISSUE, "Billing login")
            adapter.replies = [f"ROUTE: #{ISSUE} to {TOPIC} | related"]
            await home.state_link.beat(now=self.clock())
            await self.drain(home)
            self.assertEqual(len(self.start_rows(home, TOPIC)), 1)
            # The wake turn assigns nothing; it holds the item with a reason.
            adapter.replies = [f"PHASE: #{ISSUE} blocked — waits for #{EARLIER}"]
            await home._heartbeat_tick(now=self.clock() + 1)
            await self.drain(home)
            link = next(item for item in (store.read(K.topic(TOPIC)) or {}).get("links") or []
                        if str(item.get("ref") or "").endswith(f"/issues/{ISSUE}"))
            self.assertEqual(link.get("phase"), "blocked")
            self.assertIn(f"#{EARLIER}", str(link.get("blocked_on") or ""))
            self.assertEqual(self.start_rows(home, TOPIC, open_only=True), [],
                             "the hold did not close the assign-or-hold row")
            await home._heartbeat_tick(now=self.clock() + 2)
            await self.drain(home)
            turns = len(self.turns_in(adapter, TOPIC))
            # Advance 24 hours: a held item's ladder must be silent.
            start = self.clock()
            for step in range(1, 49):
                await home._heartbeat_tick(now=start + step * 1800)
                await self.drain(home)
            self.assertEqual(len(self.turns_in(adapter, TOPIC)), turns,
                             "a held item kept waking its coordinator")

        run(go())

    def test_unassigned_item_left_24h_starts_only_first_wake_and_ladder_steps(self):
        adapter = Recorder()
        home = self.make_channel("Hermes", adapter=adapter)
        self.start(home)

        async def go():
            self.clock.t = time.time()
            store = await self.ready(home)
            await self.waiting(store, ISSUE, "Billing login")
            adapter.replies = [f"ROUTE: #{ISSUE} to {TOPIC} | related"]
            await home.state_link.beat(now=self.clock())
            await self.drain(home)
            self.assertEqual(len(self.start_rows(home, TOPIC)), 1)
            start = self.clock()
            counts = []
            for step in range(1, 145):
                now = start + step * 600
                self.clock.t = now
                await home._heartbeat_tick(now=now)
                await self.drain(home)
                counts.append(len(self.turns_in(adapter, TOPIC)))
            rows = self.start_rows(home, TOPIC)
            self.assertEqual(len(rows), 1, "the unassigned row vanished")
            self.assertTrue(rows[0].is_open)
            # One first wake, then only the existing ladder's one-time steps; nothing
            # starts after the ladder has finished and 24 hours pass 99 times over.
            self.assertEqual(counts[0], 1, f"expected one first wake: {counts}")
            # First wake, the wake ladder's repeat nudge and admin escalation, then the
            # stall ladder's reminder, coordinator and admin rungs: each happens once.
            self.assertEqual(counts[-1], 6,
                             f"unassigned item started unexpected turns: {counts}")
            self.assertEqual(counts[48:], [6] * (len(counts) - 48),
                             f"turns continued after the ladder finished: {counts}")
            self.assertEqual(rows[0].stalls, 3,
                             "the existing stall ladder did not run to its last step")
            self.assertTrue(rows[0].escalated, "the wake ladder did not escalate once")

        run(go())


class BlockedReasonTests(unittest.TestCase):
    def test_blocked_phase_reason_is_parsed_and_survives_a_request_round_trip(self):
        lines = parse_lines(f"PHASE: #{ISSUE} blocked — waits for #{EARLIER}")
        self.assertEqual(len(lines), 1)
        self.assertEqual(getattr(lines[0], "reason", ""), f"waits for #{EARLIER}")
        self.assertEqual(lines[0].phase, "blocked")
        from swarmly.telegram.state_link import StateLink
        rows = StateLink._encode_request_lines(lines)
        decoded, refused = StateLink._decode_request_lines({"lines": rows})
        self.assertEqual(refused, [])
        self.assertEqual(getattr(decoded[0], "reason", ""), f"waits for #{EARLIER}")
        # A reason is only for blocked; another phase keeps the old malformed refusal.
        _lines, refused = parse_lines_with_refusals(f"PHASE: #{ISSUE} review — not blocked")
        self.assertEqual(len(refused), 1)


class DisplayTests(RoutedStartCase):
    def test_unassigned_development_shows_not_started_in_list_overview_and_dashboard(self):
        home = self.make_channel("Hermes", adapter=Recorder())
        self.start(home)

        async def go():
            store = await self.ready(
                home, topic_links=[work_link(ISSUE), work_link(EARLIER, phase="review",
                                                               assignees=("Codex",))])
            home._rebuild_router()
            project = home.effective_projects()["app"]
            table = hc.render_topic_table(home, project, now=self.clock())
            self.assertIn(f"#{ISSUE} not started", table)
            self.assertNotIn(f"#{ISSUE} development", table)
            self.assertIn(f"#{EARLIER} review", table)
            details = hc.render_topic_details(home, project, TOPIC, now=self.clock())
            self.assertIn("not started", details)
            self.assertNotIn("development", details)
            listing = home.state_link.registry.describe(store)
            self.assertIn("not started", listing)
            self.assertNotIn("development", listing)
            record = store.read(K.topic(TOPIC))
            cards = {card["id"]: card for card in webui.link_cards(
                record["links"], now=self.clock())}
            self.assertEqual(cards[f"L{ISSUE}"]["phase"], "not started")
            self.assertEqual(cards[f"L{EARLIER}"]["phase"], "review")
            closed_dev = work_link(1024, status="closed")
            closed_card = webui.link_cards([closed_dev], now=self.clock())[0]
            self.assertEqual(closed_card["phase"], "development",
                             "a closed unassigned item must not read not started")
            # The unassigned item is still development for the stage filter: only the
            # shown label changes.
            self.assertEqual(topic_filter.item_stage(cards[f"L{ISSUE}"]), "development")

        run(go())


class ReportFinishedTests(RoutedStartCase):
    def test_finished_report_names_still_open_unheld_work_and_keeps_the_row(self):
        adapter = Recorder()
        home = self.make_channel("Hermes", adapter=adapter)
        self.start(home)

        async def go():
            store = await self.ready(home, topic_links=[work_link(EARLIER)])
            await self.waiting(store, ISSUE, "Billing login")
            adapter.replies = [f"ROUTE: #{ISSUE} to {TOPIC} | related"]
            await home.state_link.beat(now=self.clock())
            await self.drain(home)
            self.assertEqual(len(self.start_rows(home, TOPIC)), 1)
            # The topic coordinator reports #1025 finished while #1026 is still open and
            # not held; no extra home turn may start.
            adapter.replies = [f"REPORT: #{EARLIER} done shipped"]
            before_home_turns = len(adapter.seen)
            await home.handle_event(self.admin("report done", thread_id=TOPIC,
                                               message_id=90))
            await self.drain(home)
            after = adapter.seen
            self.assertEqual(len(after), before_home_turns + 1,
                             "the report started an extra turn")
            report_text = store.read(K.issue_report(REPO, EARLIER)) or {}
            self.assertIn(f"#{ISSUE}", str(report_text.get("text") or ""),
                          f"the report does not name the open item: {report_text}")
            self.assertTrue(any(f"#{ISSUE}" in text and "not started" in text
                                for text in self.sent_texts(home)),
                            self.sent_texts(home))
            self.assertEqual(len(self.start_rows(home, TOPIC, open_only=True)), 1,
                             "the finished report closed the open item's row")

        run(go())

    def test_report_back_summary_names_still_open_unheld_work(self):
        adapter = Recorder()
        home = self.make_channel("Hermes", adapter=adapter)
        self.start(home)

        async def go():
            store = await self.ready(home, topic_links=[work_link(EARLIER),
                                                         work_link(ISSUE)])
            home._topic_origins[(GROUP, TOPIC)] = (GROUP, None)
            adapter.replies = ["Done here.\nREPORT_BACK: finished the login work"]
            await home.handle_event(self.admin("finish it", thread_id=TOPIC,
                                               message_id=91))
            await self.drain(home)
            self.assertTrue(
                any("finished the login work" in text and f"#{ISSUE}" in text
                    for text in self.sent_texts(home)),
                self.sent_texts(home))

        run(go())


if __name__ == "__main__":
    unittest.main()
