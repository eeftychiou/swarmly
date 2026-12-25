"""A topic routes by its own roster coordinator; unbound topics by the swarm lease.

#981 (slice 3 of #978): the topic's roster names its coordinator (chosen at /topic new or
inherited from the project, and changeable with /role in the topic). Routing follows that
coordinator, even when another bot holds the project's lease; while the coordinator is down
the holder records one stand-in and routing follows it until the coordinator returns.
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
UNBOUND = 9500
GROUP = -1001234567890
MEMBERS = {"Reasonix": {"roles": ["coordinator"]},
           "Hermes": {"roles": ["reviewer"]},
           "Codex": {"roles": ["developer"]}}


class ProjectLeaseRoutingTests(unittest.TestCase):
    def setUp(self):
        self.loop = asyncio.new_event_loop()
        self.addCleanup(self.loop.close)
        self.server = Clock()
        self.group = FakeGroup(self.server)

    def channel(self, alias, *, up=(), down=()):
        from tests.test_telegram_channel import make_channel, make_config
        config = make_config(
            agent={"alias": alias},
            state={"backend": "telegram"},
            projects={"app": {"repo": "org/app", "topics": [TOPIC],
                              "members": dict(MEMBERS)}})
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

    def both(self, *, up=("Codex",), down=("Reasonix",)):
        hermes, hstore = self.channel("Hermes", up=up, down=down)
        codex, cstore = self.channel("Codex", up=up, down=down)
        return (hermes, hstore), (codex, cstore)

    def swarm_lease(self, store, holder="Codex"):
        """The swarm lease, claimed by its own holder (a claim in another's name is refused)."""
        self.loop.run_until_complete(store.write(
            "lease", {"holder": holder, "term": 1, "ttl": 600.0}, confirm=True))

    def project_coordinator(self, channel):
        """Reasonix (the regular coordinator) is down, so Hermes holds the project lease."""
        claims = channel.check_project_leases(now=self.server())
        self.assertEqual([claim.alias for claim in claims], ["Hermes"], claims)

    def test_a_project_topic_routes_by_its_roster_coordinator_or_stand_in(self):
        (hermes, _hstore), (codex, cstore) = self.both()
        self.project_coordinator(hermes)
        self.swarm_lease(cstore, "Codex")            # the swarm lease is another bot's

        facts = hermes.state_link.route_facts(GROUP, TOPIC)
        self.assertIsNotNone(facts)
        self.assertEqual(facts.coordinator, "hermes")

        # ... and a project's developer, even the swarm's lease holder, is not dispatched.
        self.assertEqual(codex.state_link.route_facts(GROUP, TOPIC).coordinator, "hermes")

    def test_the_project_coordinator_takes_the_topics_unaddressed_message(self):
        from tests.test_telegram_channel import ADMIN_ID, event
        (hermes, _hstore), (codex, cstore) = self.both()
        self.project_coordinator(hermes)
        self.swarm_lease(cstore, "Codex")
        message = event("what is left on the round?", author_id=ADMIN_ID, username="admin",
                        is_bot=False, thread_id=TOPIC)
        self.assertEqual(hermes.should_respond(message),
                         (True, "registry: the coordinator takes every message in the topic"))
        self.assertFalse(codex.should_respond(message)[0])

    def test_a_topic_with_no_project_routes_by_the_swarm_lease(self):
        (hermes, _hstore), (codex, cstore) = self.both()
        self.project_coordinator(hermes)
        self.swarm_lease(cstore, "Codex")
        facts = hermes.state_link.route_facts(GROUP, UNBOUND)
        self.assertIsNotNone(facts)
        self.assertEqual(facts.coordinator, "codex")

    def test_a_down_coordinator_routes_to_a_stand_in_even_without_a_project_lease(self):
        (hermes, _hstore), (codex, cstore) = self.both()
        del codex
        self.swarm_lease(cstore, "Codex")
        # Reasonix (the roster coordinator) is down; Hermes is an available reviewer, so the
        # topic keeps a coordinator instead of going silent while the lease is absent.
        facts = hermes.state_link.route_facts(GROUP, TOPIC)
        self.assertIsNotNone(facts)
        self.assertEqual(facts.coordinator, "hermes")


if __name__ == "__main__":      # pragma: no cover
    unittest.main()
