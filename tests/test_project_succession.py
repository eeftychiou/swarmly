"""Project succession and hand-back on the lease (dashboard v2 §6.3, 5.3b / #643).

Member order decides who may coordinate next: the regular coordinator first, then the
members after it in the project's order, wrapping. A member qualifies only while it is up
(not down, held, frozen or quarantined) and may hold the coordinator role beside its own
(coordinator + developer is banned, §6.2). A live holder renews; when it lapses, the first
qualifying member claims. An acting coordinator hands back to a returning regular
coordinator at its next renewal boundary, never mid-turn. When no member qualifies the
project is auto-paused, derived, with no store write.
"""

from __future__ import annotations

import asyncio
import unittest

from swarmly.state import keys as K
from swarmly.state.telegram_store import TelegramStore
from swarmly.telegram.presence import Presence, Pulse
from tests.test_state_store import Clock, FakeGroup, FakeIO

PROJECT = "app"
TOPIC = 9400

THREE = {"Reasonix": {"roles": ["coordinator"]},
         "Hermes": {"roles": ["reviewer"]},
         "Codex": {"roles": ["developer"]}}
TWO = {"Reasonix": {"roles": ["coordinator"]},
       "Hermes": {"roles": ["developer"]}}
FOUR = {"Reasonix": {"roles": ["coordinator"]},
        "Hermes": {"roles": ["reviewer"]},
        "Codex": {"roles": ["developer"]},
        "Claudebot": {"roles": ["qa-tester"]}}


class SuccessionTests(unittest.TestCase):
    def setUp(self):
        self.loop = asyncio.new_event_loop()
        self.addCleanup(self.loop.close)
        self.server = Clock()
        self.group = FakeGroup(self.server)

    def channel(self, alias, members, *, up=(), down=()):
        from tests.test_telegram_channel import make_channel, make_config
        config = make_config(
            agent={"alias": alias},
            state={"backend": "telegram"},
            projects={"app": {"repo": "org/app", "topics": [TOPIC],
                              "members": dict(members)}})
        channel = make_channel(config)
        store = TelegramStore(alias, FakeIO(self.group, alias), clock=self.server)
        store.CONFIRM_SECONDS = 0.0
        self.group.stores[alias] = store
        self.loop.run_until_complete(store.start())
        channel.state_link.store = store
        channel._lease_clock = self.server
        channel.__dict__["_loop"] = self.loop
        channel.presence_clock = self.server
        table = Presence(self.server(), down_after=60.0, grace=0.0)
        channel._presence = table
        for who in up:
            table.note(Pulse(alias=who, at=self.server()))
        for who in down:
            table.note(Pulse(alias=who, at=self.server() - 120.0))
        return channel, store

    def test_a_down_coordinator_fails_over_to_the_next_member_up(self):
        channel, store = self.channel("Hermes", THREE, up=("Codex",),
                                      down=("Reasonix",))
        claims = channel.check_project_leases(now=self.server())
        self.assertEqual([claim.alias for claim in claims], ["Hermes"])
        self.assertTrue(channel.project_lease(PROJECT).holds("Hermes", now=self.server()))
        value = store.read(K.lease(PROJECT))
        self.assertEqual((value["holder"], value["term"]), ("Hermes", 1))

    def test_a_developer_survivor_auto_pauses_the_project(self):
        channel, store = self.channel("Hermes", TWO, down=("Reasonix",))
        self.assertEqual(channel.check_project_leases(now=self.server()), [])
        self.assertIsNone(store.read(K.lease(PROJECT)))
        self.assertTrue(channel.project_auto_paused(PROJECT, now=self.server()))

    def test_the_acting_coordinator_hands_back_at_its_next_boundary(self):
        # Both stores exist from the start, so each sees every op the other writes.
        hermes, _hstore = self.channel("Hermes", THREE, up=("Codex",),
                                       down=("Reasonix",))
        reasonix, rstore = self.channel("Reasonix", THREE, up=("Hermes", "Codex"))
        self.assertEqual([c.alias for c in hermes.check_project_leases(now=self.server())],
                         ["Hermes"])
        # The regular coordinator returns; the acting holder reaches its renewal boundary.
        self.server.t += 1900
        hermes._presence.note(Pulse(alias="Reasonix", at=self.server()))
        self.assertEqual(hermes.check_project_leases(now=self.server()), [])
        yielded = hermes.project_lease(PROJECT).state(now=self.server())
        self.assertFalse(yielded.live(self.server()))
        self.assertTrue(yielded.claim.yielded)
        # The regular coordinator's own beat takes the handed-back lease at the next term.
        self.assertEqual([c.alias for c in reasonix.check_project_leases(now=self.server())],
                         ["Reasonix"])
        value = rstore.read(K.lease(PROJECT))
        self.assertEqual((value["holder"], value["term"]), ("Reasonix", 2))

    def test_an_acting_coordinator_in_a_turn_renews_instead_of_handing_back(self):
        hermes, _store = self.channel("Hermes", THREE, up=("Codex",),
                                      down=("Reasonix",))
        self.assertEqual([c.alias for c in hermes.check_project_leases(now=self.server())],
                         ["Hermes"])
        self.server.t += 1900
        hermes._presence.note(Pulse(alias="Reasonix", at=self.server()))
        pending = self.loop.create_future()
        self.addCleanup(pending.cancel)
        hermes._turns = [pending]                       # mid-turn: not a boundary
        claims = hermes.check_project_leases(now=self.server())
        self.assertEqual([c.alias for c in claims], ["Hermes"])
        state = hermes.project_lease(PROJECT).state(now=self.server())
        self.assertTrue(state.live(self.server()))
        self.assertFalse(state.claim.yielded)


    def test_a_frozen_live_holder_stops_renewing_and_the_ttl_frees_it(self):
        """A holder that froze stops at the beat: no write, and after the TTL the next member
        up takes the lease -- the live claim is never displaced before expiry."""
        hermes, store = self.channel("Hermes", FOUR, up=("Codex", "Claudebot"),
                                     down=("Reasonix",))
        claudebot, cstore = self.channel("Claudebot", FOUR, up=("Codex",),
                                         down=("Reasonix",))
        self.assertEqual([c.alias for c in hermes.check_project_leases(now=self.server())],
                         ["Hermes"])
        claimed_at = store.log.entries[K.lease(PROJECT)].at

        hermes._frozen = True
        self.server.t += 1900                       # a renewal was due
        self.assertEqual(hermes.check_project_leases(now=self.server()), [])
        self.assertEqual(store.log.entries[K.lease(PROJECT)].at, claimed_at)

        # Past the TTL the next member up takes it; Hermes still names the term it yielded
        # to nobody, and Codex (developer) may not coordinate.
        self.server.t = claimed_at + 3700
        claudebot._presence.note(Pulse(alias="Hermes", at=self.server(), frozen=True))
        self.assertEqual([c.alias for c in claudebot.check_project_leases(now=self.server())],
                         ["Claudebot"])
        value = cstore.read(K.lease(PROJECT))
        self.assertEqual((value["holder"], value["term"]), ("Claudebot", 2))

    def test_a_quarantined_live_holder_stops_renewing(self):
        hermes, store = self.channel("Hermes", FOUR, up=("Codex", "Claudebot"),
                                     down=("Reasonix",))
        self.assertEqual([c.alias for c in hermes.check_project_leases(now=self.server())],
                         ["Hermes"])
        claimed_at = store.log.entries[K.lease(PROJECT)].at
        hermes._is_quarantined = lambda alias: str(alias).strip().lower() == "hermes"
        self.server.t += 1900                       # a renewal was due
        self.assertEqual(hermes.check_project_leases(now=self.server()), [])
        self.assertEqual(store.log.entries[K.lease(PROJECT)].at, claimed_at)


if __name__ == "__main__":      # pragma: no cover
    unittest.main()
