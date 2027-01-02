"""Acceptance tests for #1057: refused LINK/ASSIGN lines hold the reply's hand-off.

Driven through the public paths: the coordinator's reply (handle_event + adapter reply), the
state link's approval/assign paths, and peer channels' handle_event.
"""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from types import SimpleNamespace

from swarmly.state import approvals as approvals_mod
from swarmly.state import keys as K
from swarmly.state.store import MemoryLog, MemoryStore
from swarmly.telegram.adapters.base import AdapterReply
from tests.aio import run
from tests.test_build_record_1067 import (
    ADMIN_ID,
    GROUP,
    ITEM,
    REPO,
    T1,
    T2,
    BuildRecordCase,
    Recorder,
    topic_record,
    work_link,
)
from tests.test_state_store import Clock as StoreClock
from tests.test_telegram_channel import event


class ScriptedCoordinator(Recorder):
    def __init__(self, alias):
        super().__init__(alias)
        self.replies = []

    async def respond(self, message):
        self.prompts.append(message.text or "")
        self.started.set()
        if self.gate is not None:
            await self.gate.wait()
        text = self.replies.pop(0) if self.replies else "NO_REPLY"
        return AdapterReply(text=text, ok=True)


class RefusedHandoffCase(BuildRecordCase):
    def make_swarm(self, tmp):
        channels = super().make_swarm(tmp)
        coord = channels["Claudebot"]
        adapter = ScriptedCoordinator("Claudebot")
        coord.adapter = adapter
        coord._adapter_for = lambda chat, thread, a=adapter: a
        coord._topic_adapter = lambda workdir, suffix, a=adapter: a
        self.adapters["Claudebot"] = adapter
        return channels

    def coordinator_reply(self, reply, *, tid=T1, message_id=500):
        coord = self.channels["Claudebot"]
        coord = coord
        script = self.adapters["Claudebot"]
        script.replies = [reply]
        ev = event("please proceed with the plan", author_id=ADMIN_ID, username="admin",
                   is_bot=False, thread_id=tid, message_id=message_id)
        run(coord.handle_event(ev))
        tasks = [t for t in getattr(coord, "_mirror_tasks", set()) if not t.done()]
        if tasks:
            run(asyncio.gather(*tasks))

    def held(self):
        store = self.channels["Claudebot"].state_link.store
        run(store.refresh())
        out = []
        for key in store.keys("held-handoff/"):
            value = store.read(key)
            if isinstance(value, dict):
                out.append(value)
        return out

    def sent(self, alias="Claudebot"):
        return "\n".join(row["text"] for row in self.channels[alias]._test_sender.sent)

    def open_handoff_rows(self, alias="Claudebot"):
        channel = self.channels[alias]
        try:
            rows = channel.owed_store().load()
        except Exception:
            return []
        return [row for row in rows if row.is_open and row.kind == "handoff"]

    def approve_and_assign(self, number, peer_alias="Hermes", *, tid=T1):
        coord = self.channels["Claudebot"]
        run(coord.state_link.approve_item(REPO, number, by="admin:1", source="card"))

        async def assign():
            coord.state_link.note_reply(
                GROUP, tid,
                f"LINK: #{number} as work\nASSIGN: @{peer_alias} #{number} as developer")
            tasks = [t for t in getattr(coord.state_link, "_tasks", ()) if not t.done()]
            if tasks:
                await asyncio.gather(*tasks)
        run(assign())
        for ch in self.channels.values():
            run(ch.state_link.store.refresh())


class RefusedHandoffTests(RefusedHandoffCase):
    def test_refused_handoff_starts_no_turn_and_opens_no_owed_row(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.start_swarm(tmp)
            reply = ("LINK: #1069 as work\nASSIGN: @Hermes #1069 as developer\n"
                     "@HermesBot: build o/r#1069")
            self.coordinator_reply(reply)
            held = self.held()
            self.assertEqual(len(held), 1, f"no hand-off was held: {held}")
            self.assertEqual(held[0].get("number"), 1069)
            self.assertEqual(held[0].get("peer"), "Hermes")
            self.assertIn("not approved", str(held[0].get("reason") or ""))
            self.assertNotIn("build o/r#1069", self.sent("Claudebot"))
            told = self.sent("Claudebot")
            self.assertIn("Held hand-off", told)
            self.assertIn("Hermes", told)
            self.assertIn("1069", told)
            self.assertEqual(self.open_handoff_rows(), [])
            self.assertEqual(self.channels["Claudebot"]._pending_handoffs, {})
            # Even if the posted reply is replayed to the peer, it starts no turn.
            posted = [row["text"] for row in self.channels["Claudebot"]._test_sender.sent
                      if "LINK: #1069" in row["text"] or "ASSIGN:" in row["text"]]
            for text in posted:
                self.handoff("Hermes", text, T1, 550)
            self.assertEqual(len(self.adapters["Hermes"].prompts), 0,
                             "the held hand-off still started a peer turn")

    def test_approving_and_assigning_delivers_the_held_handoff_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.start_swarm(tmp)
            self.coordinator_reply(
                "LINK: #1069 as work\nASSIGN: @Hermes #1069 as developer\n"
                "@HermesBot: build o/r#1069")
            self.assertEqual(len(self.held()), 1)

            self.approve_and_assign(1069)
            self.assertEqual(self.held(), [], "the delivered hold was not removed")
            texts = [row["text"] for row in self.channels["Claudebot"]._test_sender.sent]
            delivered = [text for text in texts if "@HermesBot: build o/r#1069" in text]
            self.assertEqual(len(delivered), 1,
                             f"the held hand-off was not delivered once: {delivered}")
            # A further beat or delivery pass does not send it again.
            run(self.channels["Claudebot"].state_link.beat())
            texts = [row["text"] for row in self.channels["Claudebot"]._test_sender.sent]
            delivered = [text for text in texts if "@HermesBot: build o/r#1069" in text]
            self.assertEqual(len(delivered), 1, "the held hand-off was delivered twice")

    def test_one_approved_and_one_refused_item_starts_only_the_approved_one(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.start_swarm(tmp)
            reply = ("LINK: #1067 as work\nASSIGN: @Hermes #1067 as developer\n"
                     "LINK: #1069 as work\nASSIGN: @Codex #1069 as developer\n"
                     "@HermesBot: build o/r#1067\n@CodexBot: build o/r#1069")
            self.coordinator_reply(reply)
            held = self.held()
            self.assertEqual([(h.get("peer"), h.get("number")) for h in held],
                             [("Codex", 1069)], held)
            posted = "\n".join(row["text"] for row in
                               self.channels["Claudebot"]._test_sender.sent)
            self.assertIn("@HermesBot: build o/r#1067", posted)
            self.assertNotIn("@CodexBot: build o/r#1069", posted)
            pending = self.channels["Claudebot"]._pending_handoffs
            self.assertNotIn((GROUP, T1, "Codex"), pending)
            # The kept hand-off reaches Hermes and starts its build; Codex gets no turn.
            self.handoff("Hermes", "@HermesBot: build o/r#1067", T1, 600)
            self.assertEqual(len(self.adapters["Hermes"].prompts), 1)
            self.assertEqual(len(self.adapters["Codex"].prompts), 0)

    def test_a_second_developer_assign_is_refused_and_held(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.start_swarm(tmp, topics=((T1, "Build 1067", (work_link(),)),
                                          (T2, "Other work", ())))
            reply = ("ASSIGN: @Codex #1067 as developer\n"
                     "@CodexBot: build o/r#1067")
            self.coordinator_reply(reply)
            held = self.held()
            self.assertEqual([(h.get("peer"), h.get("number")) for h in held],
                             [("Codex", 1067)], held)
            self.assertIn("already has a developer", str(held[0].get("reason") or ""))
            self.assertNotIn("build o/r#1067", self.sent("Claudebot"))
            self.assertNotIn((GROUP, T1, "Codex"),
                             self.channels["Claudebot"]._pending_handoffs)
            self.assertEqual([r for r in self.open_handoff_rows()
                              if r.debtor.lower() == "codex"], [])

    def test_a_refusal_while_queued_stops_the_turn_at_start(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.start_swarm(tmp, topics=(
                (T1, "Build 1067", (work_link(1067, assignees=("Codex",)),)),
                (T2, "Other work", (work_link(1068),))))
            codex = self.channels["Codex"]
            coord = self.channels["Claudebot"]
            adapter = self.adapters["Codex"]
            adapter.gate = asyncio.Event()

            async def go():
                blocker = asyncio.ensure_future(codex.handle_event(event(
                    "@CodexBot: build o/r#1067", author_id=303, username="Claude_obot",
                    is_bot=True, thread_id=T2, message_id=700)))
                await adapter.started.wait()
                # #1068 is approved when the hand-off is queued behind the running turn.
                queued = asyncio.ensure_future(codex.handle_event(event(
                    "@CodexBot: build o/r#1068", author_id=303, username="Claude_obot",
                    is_bot=True, thread_id=T2, message_id=701)))
                await asyncio.sleep(0)
                await asyncio.sleep(0)
                # The approval is withdrawn between queueing and the turn's start.
                await coord.state_link.deny_item(REPO, 1068, by="admin:1", source="card")
                adapter.gate.set()
                await asyncio.gather(blocker, queued)

            run(go())
            self.assertEqual(len(adapter.prompts), 1,
                             "the queued hand-off started a turn after the refusal")
            self.assertIn("not approved", self.sent("Codex"))

    def test_a_refusal_after_start_stops_the_turn_and_tells_the_coordinator(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.start_swarm(tmp)
            hermes = self.channels["Hermes"]
            adapter = self.adapters["Hermes"]
            adapter.gate = asyncio.Event()

            async def go():
                running = asyncio.ensure_future(hermes.handle_event(event(
                    "@HermesBot: build o/r#1067", author_id=303, username="Claude_obot",
                    is_bot=True, thread_id=T1, message_id=710)))
                await adapter.started.wait()
                coord = self.channels["Claudebot"]
                script = self.adapters["Claudebot"]
                script.replies = ["ASSIGN: @Hermes #1067 as coordinator"]
                await coord.handle_event(event(
                    "please proceed", author_id=ADMIN_ID, username="admin",
                    is_bot=False, thread_id=T1, message_id=711))
                # The coordinator was told the running turn was stopped.
                self.assertIn("Stopped Hermes", self.sent("Claudebot"))
                # Deliver the stop notice; the old developer's turn is cancelled.
                stop = next(row["text"] for row in coord._test_sender.sent
                            if "stop building" in row["text"])
                self.assertTrue(stop.startswith("⚙️ 📌 Order for o/r#1067: stop building"),
                                stop[:90])
                await hermes.handle_event(event(
                    stop, author_id=303, username="Claude_obot", is_bot=True,
                    thread_id=T1, message_id=712))
                await asyncio.sleep(0)
                self.assertTrue(adapter.cancelled,
                                "the old developer's running turn was not stopped")
                adapter.gate.set()
                try:
                    await running
                except asyncio.CancelledError:
                    pass

            run(go())

    def test_a_coordinator_blocked_phase_during_a_running_turn_stops_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.start_swarm(tmp)
            hermes = self.channels["Hermes"]
            adapter = self.adapters["Hermes"]
            adapter.gate = asyncio.Event()

            async def go():
                running = asyncio.ensure_future(hermes.handle_event(event(
                    "@HermesBot: build o/r#1067", author_id=303, username="Claude_obot",
                    is_bot=True, thread_id=T1, message_id=720)))
                await adapter.started.wait()
                await hermes.handle_event(event(
                    "PHASE: #1067 blocked — held until the admin approves it",
                    author_id=303, username="Claude_obot", is_bot=True,
                    thread_id=T1, message_id=721))
                await asyncio.sleep(0)
                self.assertTrue(adapter.cancelled,
                                "a coordinator blocked phase did not stop the running turn")
                adapter.gate.set()
                try:
                    await running
                except asyncio.CancelledError:
                    pass

            run(go())
            self.assertIn("hold", self.sent("Hermes"))


    def test_transport_notice_does_not_stop_an_unrelated_build_turn(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.start_swarm(tmp)
            hermes = self.channels["Hermes"]
            adapter = self.adapters["Hermes"]
            adapter.gate = asyncio.Event()

            async def go():
                running = asyncio.ensure_future(hermes.handle_event(event(
                    "@HermesBot: build o/r#1067", author_id=303, username="Claude_obot",
                    is_bot=True, thread_id=T1, message_id=730)))
                await adapter.started.wait()
                for notice in (
                        "⚠️ Held hand-off to @CodexBot for o/r#1069: not approved.",
                        "⏹ @CodexBot: stop building o/r#1069 — refused.",
                        "⚠️ Claudebot: Stopped Codex on o/r#1069: refused."):
                    await hermes.handle_event(event(
                        notice, author_id=303, username="Claude_obot", is_bot=True,
                        thread_id=T1, message_id=731))
                await asyncio.sleep(0)
                self.assertFalse(adapter.cancelled,
                                 "a transport notice cancelled an unrelated build turn")
                adapter.gate.set()
                await running

            run(go())
            self.assertEqual(len(adapter.prompts), 1)

    def test_two_refused_items_stop_both_building_peers(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.start_swarm(tmp)
            coord = self.channels["Claudebot"]
            store = coord.state_link.store
            for number, alias in ((1067, "Hermes"), (1068, "Codex")):
                run(store.write(f"build/o/r#{number}", {
                    "repo": REPO, "number": number, "agent": alias,
                    "chat": GROUP, "topic": T1, "since": 1.0,
                    "claim": f"c{number}"}))
            coord = self.channels["Claudebot"]
            script = self.adapters["Claudebot"]
            script.replies = ["ASSIGN: @Hermes #1067 as coordinator\n"
                              "ASSIGN: @Codex #1068 as coordinator"]
            run(coord.handle_event(event(
                "please proceed", author_id=ADMIN_ID, username="admin",
                is_bot=False, thread_id=T1, message_id=732)))
            run(store.refresh())
            self.assertIsNone(store.read("build/o/r#1067"),
                              "the first refused item's build record stayed open")
            self.assertIsNone(store.read("build/o/r#1068"),
                              "the second refused item's build record stayed open")
            told = self.sent("Claudebot")
            self.assertIn("Stopped Hermes", told)
            self.assertIn("Stopped Codex", told)

    def test_a_non_holder_coordinator_holds_then_delivers_after_the_holder_applies(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.start_swarm(tmp)
            coord = self.channels["Claudebot"]
            holder = self.channels["Codex"]

            async def transfer():
                await coord.state_link.store.release_lease()
                await holder.state_link.store.refresh()
                await holder.state_link.store.claim_lease(10 ** 6)
                await coord.state_link.store.refresh()

            run(transfer())
            self.coordinator_reply(
                "LINK: #1067 as work\nASSIGN: @Hermes #1067 as developer\n"
                "@HermesBot: build o/r#1067")
            held = self.held()
            self.assertEqual(len(held), 1,
                             "a non-holder coordinator did not hold its hand-off")
            self.assertIn("awaiting the lease holder", str(held[0].get("reason") or ""))
            self.assertNotIn("build o/r#1067", self.sent("Claudebot"))
            # The lease holder applies the request, but only the authoring bot delivers.
            run(holder.state_link.process_requests())
            for ch in self.channels.values():
                run(ch.state_link.store.refresh())
            self.assertEqual(len(self.held()), 1,
                             "a non-author bot delivered the hold")
            self.assertEqual([row["text"] for row in coord._test_sender.sent
                              if "@HermesBot: build o/r#1067" in row["text"]], [])
            run(coord.state_link.beat())
            self.assertEqual(self.held(), [])
            delivered = [row["text"] for row in coord._test_sender.sent
                         if "@HermesBot: build o/r#1067" in row["text"]]
            self.assertEqual(len(delivered), 1, delivered)

    def test_a_bot_cannot_write_another_coordinators_hold(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.start_swarm(tmp)
            codex = self.channels["Codex"]

            async def forged():
                return await codex.state_link.store.write(
                    "held-handoff/claudebot/forged", {
                        "id": "forged", "chat": GROUP, "topic": T1,
                        "peer": "Hermes", "handle": "hermesbot",
                        "text": "@HermesBot: build o/r#1067",
                        "repo": REPO, "number": 1067, "ref": "#1067",
                        "reason": "not approved", "by": "Claudebot", "at": 1.0})

            result = run(forged())
            self.assertFalse(result.applied,
                             "another bot could write a hold under the coordinator's key")
            store = self.channels["Claudebot"].state_link.store
            run(store.refresh())
            self.assertIsNone(store.read("held-handoff/claudebot/forged"))

    def test_two_deliverers_post_a_hold_once(self):
        from swarmly.telegram.handoff_holds import deliver_ready
        from tests.test_build_record_1067 import work_link

        class Channel:
            def __init__(self):
                self.sent = []
                self.config = SimpleNamespace(
                    identity=SimpleNamespace(alias="Claudebot",
                                             home_channel_id=GROUP),
                    peers={"Hermes": "HermesBot"})

            async def send(self, text, **kwargs):
                self.sent.append(text)

        class GatedStore(MemoryStore):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.gate = asyncio.Event()
                self.entered = asyncio.Event()
                self.once = True

            async def write(self, key, value, **kwargs):
                if self.once:
                    self.once = False
                    self.entered.set()
                    await self.gate.wait()
                return await super().write(key, value, **kwargs)

        clock = StoreClock()
        shared = MemoryLog(clock=clock)
        writer = MemoryStore("Claudebot", shared, clock=clock)

        async def seed():
            await writer.start()
            await writer.claim_lease(10 ** 6)
            await approvals_mod.record_approval(writer, REPO, 1069, by="admin:1")
            await writer.write(K.topic(T1), topic_record(
                T1, "Build 1069", (work_link(1069),)))
            await writer.write("held-handoff/claudebot/hold1", {
                "id": "hold1", "chat": GROUP, "topic": T1, "peer": "Hermes",
                "handle": "hermesbot", "text": "@HermesBot: build o/r#1069",
                "repo": REPO, "number": 1069, "ref": "#1069",
                "reason": "held", "by": "Claudebot", "at": 1.0})

        run(seed())
        a = GatedStore("Claudebot", shared, clock=clock)
        b = MemoryStore("Claudebot", shared, clock=clock)
        run(a.start())
        run(b.start())
        channel = Channel()

        async def race():
            first = asyncio.ensure_future(deliver_ready(channel, a))
            await a.entered.wait()
            second = await deliver_ready(channel, b)
            a.gate.set()
            return await first, second

        one, two = run(race())
        self.assertEqual(one + two, 1, (one, two))
        self.assertEqual(len(channel.sent), 1,
                         "the held hand-off was posted twice in a delivery race")


if __name__ == "__main__":
    unittest.main()
