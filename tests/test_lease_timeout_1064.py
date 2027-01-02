"""Acceptance tests for #1064: project lease renewals behind the group pacer.

A renewal write that waits past CALL_SECONDS must count as unknown while the lease is
still live, keep the hand-over note, cancel the waiting write so it cannot land beside
the next renewal, and log one short line without a traceback. Follow-up #1148 covers a
claim timeout with no live lease, the returned claims, and a refresh timeout.
"""

from __future__ import annotations

import asyncio
import unittest
from unittest import mock

from swarmly.state.telegram_store import TelegramStore
from swarmly.telegram.wire import parse_message
from tests.test_state_store import Clock, FakeGroup, FakeIO
from tests.test_telegram_channel import GROUP, ADMIN_ID, make_channel, make_config

PROJECT = "app"
MEMBERS = {"Hermes": {"roles": ["coordinator"]},
           "Codex": {"roles": ["developer"]}}


class HoldingIO(FakeIO):
    """FakeIO that can hold a chosen state-line ref before it is posted."""

    def __init__(self, group, alias):
        super().__init__(group, alias)
        self.hold_ref = None
        self.gates = []
        self.posts = []

    @staticmethod
    def ref_of(text: str) -> str:
        try:
            envelope, _body = parse_message(text or "")
            return str(envelope.ref or "")
        except Exception:                              # noqa: BLE001 - as a test helper
            return ""

    async def post_line(self, text):
        ref = self.ref_of(text)
        if self.hold_ref and ref == self.hold_ref:
            gate = asyncio.Event()
            self.gates.append(gate)
            await gate.wait()
        posted = await super().post_line(text)
        self.posts.append(ref)
        return posted

    def release(self):
        for gate in self.gates:
            gate.set()


class HoldingStore(TelegramStore):
    """Store whose refresh can be held after a chosen number of successful calls."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.hold_refresh_after = None
        self.refresh_gates = []

    async def refresh(self):
        if self.hold_refresh_after is not None:
            if self.hold_refresh_after <= 0:
                gate = asyncio.Event()
                self.refresh_gates.append(gate)
                await gate.wait()
            else:
                self.hold_refresh_after -= 1
        return await super().refresh()

    def release_refresh(self):
        self.hold_refresh_after = None
        for gate in self.refresh_gates:
            gate.set()


class LeaseTimeoutTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.group = FakeGroup(self.clock)

    def make(self):
        config = make_config(
            agent={"alias": "Hermes", "name": "HermesBot",
                   "home_channel_id": GROUP, "admin_user_id": ADMIN_ID},
            state={"backend": "telegram"},
            limits={"lease_renew_seconds": 120.0, "takeover_minutes": 10.0},
            projects={PROJECT: {"repo": "org/app", "topics": [9400],
                                "members": dict(MEMBERS)}})
        channel = make_channel(config)
        io = HoldingIO(self.group, "Hermes")
        store = HoldingStore("Hermes", io, clock=self.clock)
        store.CONFIRM_SECONDS = 0.0
        self.group.stores["Hermes"] = store
        channel.state_link.store = store
        channel._lease_clock = self.clock
        channel.config.identity.role = "coordinator"
        return channel, store, io

    def test_a_timed_out_renewal_keeps_the_hand_over_note_and_the_holder_rights(self):
        channel, store, io = self.make()

        async def go():
            channel.__dict__["_loop"] = asyncio.get_running_loop()
            await store.start()
            await channel.check_lease(now=self.clock())
            channel._handover_pending[PROJECT] = "the last round"
            initial = channel.project_lease(PROJECT).state(now=self.clock())
            self.assertTrue(initial.holds("Hermes", self.clock()))
            self.clock.t += 130                         # renewal due, TTL still live

            io.hold_ref = "lease/app"
            with mock.patch("swarmly.telegram.store_lease.CALL_SECONDS", 0.25):
                with self.assertLogs("swarmly.telegram", level="WARNING") as logs:
                    claims = await asyncio.to_thread(channel.check_project_leases,
                                                     now=self.clock())

            self.assertEqual(len(logs.records), 1, logs.output)
            self.assertIn("timed out", logs.records[0].getMessage())
            self.assertIsNone(logs.records[0].exc_info)
            self.assertNotIn("Traceback", "\n".join(logs.output))
            self.assertIn(PROJECT, channel._handover_pending)
            state = channel.project_lease(PROJECT).state(now=self.clock())
            self.assertTrue(state.holds("Hermes", self.clock()))
            self.assertAlmostEqual(state.expires_at, initial.expires_at, delta=1e-6)
            self.assertEqual(claims, [initial.claim])

            for _ in range(20):
                await asyncio.sleep(0)
            io.release()
            for _ in range(20):
                await asyncio.sleep(0)
            self.assertEqual([ref for ref in io.posts if ref == "lease/app"],
                             ["lease/app"])

            self.clock.t = initial.expires_at + 1.0
            self.assertFalse(
                channel.project_lease(PROJECT).state(now=self.clock()).holds(
                    "Hermes", self.clock()))

        asyncio.run(go())

    def test_a_timed_out_renewal_does_not_write_twice(self):
        channel, store, io = self.make()

        async def go():
            channel.__dict__["_loop"] = asyncio.get_running_loop()
            await store.start()
            await channel.check_lease(now=self.clock())
            self.clock.t += 130                         # renewal due, TTL still live

            io.hold_ref = "lease/app"
            with mock.patch("swarmly.telegram.store_lease.CALL_SECONDS", 0.25):
                await asyncio.to_thread(channel.check_project_leases, now=self.clock())
            for _ in range(20):
                await asyncio.sleep(0)
            io.release()                                # wake anything still waiting
            for _ in range(20):
                await asyncio.sleep(0)
            self.assertEqual([ref for ref in io.posts if ref == "lease/app"],
                             ["lease/app"],
                             "the timed-out renewal landed beside the next one")

            io.hold_ref = None                          # unblock the next renewal
            await asyncio.to_thread(channel.check_project_leases, now=self.clock())
            for _ in range(20):
                await asyncio.sleep(0)
            self.assertEqual([ref for ref in io.posts if ref == "lease/app"],
                             ["lease/app", "lease/app"])

        asyncio.run(go())

    def test_a_timed_out_first_claim_on_an_empty_lease_drops_the_note(self):
        channel, store, io = self.make()

        async def go():
            channel.__dict__["_loop"] = asyncio.get_running_loop()
            await store.start()
            channel._handover_pending[PROJECT] = "a stale round"
            self.assertEqual(
                channel.project_lease(PROJECT).state(now=self.clock()).status, "absent")

            io.hold_ref = "lease/app"
            with mock.patch("swarmly.telegram.store_lease.CALL_SECONDS", 0.25):
                with self.assertLogs("swarmly.telegram", level="WARNING") as logs:
                    claims = await asyncio.to_thread(channel.check_project_leases,
                                                     now=self.clock())

            self.assertEqual(len(logs.records), 1, logs.output)
            self.assertIn("timed out", logs.records[0].getMessage())
            self.assertIsNone(logs.records[0].exc_info)
            self.assertNotIn("Traceback", "\n".join(logs.output))
            self.assertNotIn(PROJECT, channel._handover_pending)
            self.assertEqual(claims, [])
            self.assertFalse(channel.project_lease(PROJECT).state(
                now=self.clock()).live(self.clock()))

            for _ in range(20):
                await asyncio.sleep(0)
            io.release()
            for _ in range(20):
                await asyncio.sleep(0)
            self.assertEqual([ref for ref in io.posts if ref == "lease/app"], [])

        asyncio.run(go())

    def test_a_timed_out_refresh_in_claim_keeps_the_note_and_logs_one_short_line(self):
        channel, store, io = self.make()

        async def go():
            channel.__dict__["_loop"] = asyncio.get_running_loop()
            await store.start()
            await channel.check_lease(now=self.clock())
            channel._handover_pending[PROJECT] = "the last round"
            initial = channel.project_lease(PROJECT).state(now=self.clock())
            self.clock.t += 130                         # renewal due, TTL still live
            store.hold_refresh_after = 1                 # repair's refresh passes

            with mock.patch("swarmly.telegram.store_lease.CALL_SECONDS", 0.25):
                with self.assertLogs("swarmly.telegram", level="WARNING") as logs:
                    claims = await asyncio.to_thread(channel.check_project_leases,
                                                     now=self.clock())

            self.assertEqual(len(logs.records), 1, logs.output)
            self.assertIn("timed out", logs.records[0].getMessage())
            self.assertIsNone(logs.records[0].exc_info)
            self.assertNotIn("Traceback", "\n".join(logs.output))
            self.assertIn(PROJECT, channel._handover_pending)
            self.assertEqual(claims, [initial.claim])
            self.assertEqual([ref for ref in io.posts if ref == "lease/app"],
                             ["lease/app"])

            for _ in range(20):
                await asyncio.sleep(0)
            store.release_refresh()
            for _ in range(20):
                await asyncio.sleep(0)
            self.assertEqual([ref for ref in io.posts if ref == "lease/app"],
                             ["lease/app"])

        asyncio.run(go())

    def test_a_timed_out_swarm_renewal_logs_one_short_line_and_keeps_the_lease(self):
        channel, store, io = self.make()

        async def go():
            channel.__dict__["_loop"] = asyncio.get_running_loop()
            await store.start()
            await channel.check_lease(now=self.clock())
            initial = channel.lease_store().state(now=self.clock())
            self.assertTrue(initial.holds("Hermes", self.clock()))
            self.clock.t += 130                         # swarm renewal due

            io.hold_ref = "lease"
            with mock.patch("swarmly.telegram.store_lease.CALL_SECONDS", 0.25):
                with self.assertLogs("swarmly.telegram", level="WARNING") as logs:
                    await channel.check_lease(now=self.clock())

            self.assertEqual(len(logs.records), 1, logs.output)
            self.assertIn("timed out", logs.records[0].getMessage())
            self.assertIsNone(logs.records[0].exc_info)
            self.assertNotIn("Traceback", "\n".join(logs.output))
            state = channel.lease_store().state(now=self.clock())
            self.assertTrue(state.holds("Hermes", self.clock()))
            self.assertAlmostEqual(state.expires_at, initial.expires_at, delta=1e-6)

            for _ in range(20):
                await asyncio.sleep(0)
            io.release()
            for _ in range(20):
                await asyncio.sleep(0)
            self.assertEqual([ref for ref in io.posts if ref == "lease"], ["lease"])

        asyncio.run(go())


if __name__ == "__main__":      # pragma: no cover
    unittest.main()
