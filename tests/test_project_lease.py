"""The per-project lease on the shared state store (dashboard v2 §6.3, 5.3a / #642).

``lease/<key>`` is one compare-and-set record any bot may claim: the store's compare-and-set
picks the winner, and the claim code enforces members, the term, renewal and expiry. The
channel claims for the project's designated coordinator and refuses when the swarm has no
store lease.
"""

from __future__ import annotations

import asyncio
import unittest

from swarmly.state import keys as K
from swarmly.state.log import PROJECT_LEASE_TTL_MAX, Entry
from swarmly.state.telegram_store import TelegramStore
from swarmly.telegram.lease import LeaseError
from tests.test_state_store import Clock, FakeGroup, FakeIO, OffsetClock

PROJECT = "app"
MEMBERS = ["Hermes", "Codex"]


class ProjectLeaseTests(unittest.TestCase):
    """The primitive: claim, renew, expiry and the member gate, on the one key."""

    def setUp(self):
        self.loop = asyncio.new_event_loop()
        self.addCleanup(self.loop.close)
        self.server = Clock()
        self.group = FakeGroup(self.server)

    def store_for(self, alias, offset=0.0):
        store = TelegramStore(alias, FakeIO(self.group, alias),
                              clock=OffsetClock(self.server, offset))
        store.CONFIRM_SECONDS = 0.0
        self.group.stores[alias] = store
        self.loop.run_until_complete(store.start())
        return store

    def lease_for(self, store, members=MEMBERS, ttl=600.0):
        from swarmly.telegram.store_lease import ProjectLease
        return ProjectLease(store, self.loop, project=PROJECT, members=list(members),
                            ttl_seconds=ttl)

    def test_a_configured_ttl_above_the_cap_is_clamped_before_the_store(self):
        """takeover_minutes has no upper bound; a 180-minute lease must still claim (#682)."""
        hermes = self.store_for("Hermes")
        mine = self.lease_for(hermes, ttl=10800)            # 3 hours
        claim = mine.claim("Hermes")
        self.assertEqual(claim.term, 1)
        self.assertTrue(mine.state().holds("Hermes", self.server()))
        stored = hermes.log.entries[K.lease(PROJECT)].value
        self.assertEqual(float(stored["ttl"]), PROJECT_LEASE_TTL_MAX)

    def test_the_client_reader_clamps_a_legacy_over_cap_ttl(self):
        """A record written before the cap must read as expired in both the fold and here."""
        hermes = self.store_for("Hermes")
        now = self.server()
        hermes.log.entries[K.lease(PROJECT)] = Entry(
            value={"holder": "Hermes", "term": 1, "ttl": 10800, "project": PROJECT},
            version=1, term=1, writer="hermes", pos=1, at=now)
        mine = self.lease_for(hermes)
        state = mine.state()
        self.assertAlmostEqual(state.expires_at - now, PROJECT_LEASE_TTL_MAX, delta=2)
        self.assertTrue(state.live(now))
        self.assertFalse(state.live(now + PROJECT_LEASE_TTL_MAX + 1))

    def test_the_store_refuses_a_direct_huge_ttl_write(self):
        """Bypassing the client does not bypass the fold's cap (#682)."""
        hermes = self.store_for("Hermes")
        result = self.loop.run_until_complete(hermes.write(
            K.lease(PROJECT), {"holder": "Hermes", "term": 1, "ttl": 10 ** 12,
                               "project": PROJECT}))
        self.assertFalse(result.applied)
        self.assertIn("ttl", result.reason)

    def test_a_member_claims_renews_and_a_lapsed_lease_moves(self):
        hermes, codex = self.store_for("Hermes"), self.store_for("Codex")
        mine, theirs = self.lease_for(hermes), self.lease_for(codex)

        claim = mine.claim("Hermes")
        self.assertEqual((claim.term, claim.alias), (1, "Hermes"))
        self.assertTrue(mine.state().holds("Hermes", self.server()))
        # The fold is the store's: a peer sees the claim without refreshing its own copy.
        self.assertEqual(theirs.state().holder, "Hermes")

        self.server.t += 300                                  # a renewal inside the TTL
        renewed = mine.renew("Hermes")
        self.assertEqual(renewed.term, 1)
        self.assertGreater(renewed.expires_at, claim.expires_at)

        with self.assertRaises(LeaseError):
            theirs.claim("Codex")                             # live: wait for the lapse

        self.server.t += 700                                  # past the 600 s TTL
        self.assertFalse(theirs.state().live(self.server()))
        second = theirs.claim("Codex")
        self.assertEqual((second.term, second.alias), (2, "Codex"))
        self.assertTrue(theirs.state().holds("Codex", self.server()))
        self.assertEqual(mine.state().holder, "Codex")
        # One key holds the whole lease: the lapsed term is overwritten, not left beside it.
        self.assertEqual(hermes.keys("lease/"), [K.lease(PROJECT)])

    def test_a_non_member_cannot_claim(self):
        mine = self.lease_for(self.store_for("Hermes"))
        with self.assertRaises(LeaseError):
            mine.claim("DeepSeek")
        self.assertFalse(mine.state().holds("DeepSeek", self.server()))
        self.assertEqual(mine.state().status, "absent")

    def test_a_claim_never_goes_back_a_term(self):
        mine = self.lease_for(self.store_for("Hermes"))
        mine.claim("Hermes", term=3)
        self.assertEqual(mine.state().term, 3)
        with self.assertRaises(LeaseError):
            mine.claim("Hermes", term=2)

    def test_an_unready_store_is_unreadable_and_refuses_to_claim(self):
        store = TelegramStore("Hermes", FakeIO(self.group, "Hermes"), clock=self.server)
        mine = self.lease_for(store)
        self.assertEqual(mine.state().status, "unreadable")
        with self.assertRaises(LeaseError):
            mine.claim("Hermes")

    def test_the_lease_key_is_a_compare_and_set_with_one_winner(self):
        """Two claims against one version: the fold keeps the earlier position and the store
        refuses the later write, so the loser never believes it holds the term."""
        hermes, codex = self.store_for("Hermes"), self.store_for("Codex")
        key = K.lease(PROJECT)
        first = self.loop.run_until_complete(hermes.write(
            key, {"holder": "Hermes", "term": 1, "ttl": 600.0}, base=0))
        self.assertTrue(first.applied)
        late = self.loop.run_until_complete(codex.write(
            key, {"holder": "Codex", "term": 1, "ttl": 600.0}, base=0))
        self.assertFalse(late.applied)
        self.assertEqual(self.lease_for(hermes).state().holder, "Hermes")
        self.assertEqual(self.lease_for(codex).state().holder, "Hermes")


class ChannelProjectLeaseTests(unittest.TestCase):
    """The channel: only the designated coordinator claims, and only with the store lease."""

    def channel(self, members, *, store_mode=True):
        from tests.test_telegram_channel import make_channel, make_config
        config = make_config(
            state={"backend": "telegram"} if store_mode else {},
            projects={"app": {"repo": "org/app", "topics": [9400], "members": members}})
        return make_channel(config)

    def store_for(self, channel, group):
        store = TelegramStore("Hermes", FakeIO(group, "Hermes"), clock=group.clock)
        store.CONFIRM_SECONDS = 0.0
        channel.state_link.store = store
        channel._lease_clock = group.clock
        channel.config.identity.role = "coordinator"
        return store

    def test_check_lease_claims_and_renews_the_project_of_the_designated_coordinator(self):
        channel = self.channel({"Hermes": {"roles": ["coordinator"]},
                                "Codex": {"roles": ["developer"]}})
        group = FakeGroup(Clock())
        store = self.store_for(channel, group)
        key = K.lease(PROJECT)

        async def go():
            channel.__dict__["_loop"] = asyncio.get_running_loop()
            await store.start()
            await channel.check_lease()
            self.assertIn(key, store.keys("lease/"))          # the claim reached the store
            self.assertEqual(key, "lease/app")
            first = store.read(key)
            self.assertEqual(first["term"], 1)
            first_at = store.log.entries[key].at
            group.clock.t += 1900                             # past lease_renew_seconds
            channel._forget_lease_cache()
            await channel.check_lease()
            return first_at, store.log.entries[key].at, store.read(key)

        first_at, renewed_at, renewed = asyncio.run(go())
        self.assertGreater(renewed_at, first_at)
        self.assertEqual(renewed["term"], 1)
        self.assertEqual(renewed["ttl"], channel._lease_ttl())

    def test_a_member_who_is_not_the_coordinator_does_not_claim(self):
        channel = self.channel({"Codex": {"roles": ["coordinator"]},
                                "Hermes": {"roles": ["developer"]}})
        group = FakeGroup(Clock())
        store = self.store_for(channel, group)

        async def go():
            channel.__dict__["_loop"] = asyncio.get_running_loop()
            await store.start()
            await channel.check_lease()
            return store.keys("agent/")

        self.assertNotIn(K.lease(PROJECT), asyncio.run(go()))

    def test_without_the_store_lease_the_channel_has_no_project_lease(self):
        channel = self.channel({"Hermes": {"roles": ["coordinator"]}}, store_mode=False)
        self.assertIsNone(channel.project_lease(PROJECT))
        self.assertEqual(channel.check_project_leases(), [])


if __name__ == "__main__":      # pragma: no cover
    unittest.main()
