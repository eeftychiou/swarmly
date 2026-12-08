"""Quarantine records and the ingress drop (dashboard v2 §4.3, slice 1.3a, #559)."""

from __future__ import annotations

import asyncio
import time
import unittest
from types import SimpleNamespace as NS

from swarmly.state import keys as K
from swarmly.telegram import control_press as cp
from swarmly.telegram import routing
from swarmly.telegram.state_link import StateLink
from swarmly.telegram.wire import Envelope, MessageType
from tests.test_telegram_channel import ADMIN_ID, event, make_channel, make_config, run

GROUP = -1001234567890
PEER_ID = 5555
DESK_ID = 4242


class FakeHit:
    ids = ("ht-1",)
    source = "reply"

    def describe(self) -> str:
        return "ht-1"


class FakeLink:
    """The channel's view of the shared store, without a real Telegram store."""

    lease_mode = "off"

    def __init__(self) -> None:
        self.quarantine = {}
        self.on_machine_calls = 0

    writer = "hermes"

    async def write_quarantine(self, alias, record):
        self.quarantine[str(alias).lower()] = {**dict(record), "_writer": self.writer}
        return True

    def on_machine(self, envelope, event):
        self.on_machine_calls += 1
        return True


def channel(*, desk=None):
    overrides = {"adapter": {"type": "echo", "cwd": "/tmp"}}
    if desk is not None:
        overrides["desk"] = {"user_id": desk}
        overrides["peers"] = {"Codex": "CodexBot", "DeskBot": str(desk)}
    ch = make_channel(make_config(**overrides))
    ch.state_link = FakeLink()
    ch.honeytokens = NS(burn=lambda hit: None)
    return ch


def inbound(ch, *, private=False, message_id=1, alias="Codex"):
    raw = NS(chat=NS(type="private" if private else "group"))
    return run(ch._honeytoken_inbound(FakeHit(), event(
        "hello", author_id=PEER_ID, username=alias, is_bot=True, chat_id=GROUP,
        message_id=message_id, raw=raw)))


class TestTheRecord(unittest.TestCase):
    def test_a_self_trip_writes_a_self_record(self):
        ch = channel()
        run(ch._honeytoken_tripped(FakeHit(), event(
            "hello", author_id=ADMIN_ID, username="alice", is_bot=False,
            chat_id=GROUP, message_id=1)))
        record = ch.state_link.quarantine["hermes"]
        self.assertTrue(record.get("self"))
        self.assertEqual(record.get("_writer"), "hermes")
        self.assertEqual(record["seen_by"], "Hermes")
        self.assertIn("ht-1", record["evidence"])

    def test_a_group_inbound_hit_writes_the_senders_record(self):
        ch = channel()
        inbound(ch)
        record = ch.state_link.quarantine["codex"]
        self.assertEqual(record.get("_writer"), "hermes")
        self.assertEqual(record["seen_by"], "Hermes")
        self.assertEqual(record["message_id"], 1)
        self.assertEqual(record["chat_id"], GROUP)
        self.assertEqual(record["sender_id"], PEER_ID)
        self.assertIn("ht-1", record["evidence"])

    def test_a_dm_hit_stays_local(self):
        ch = channel()
        inbound(ch, private=True)
        self.assertEqual(ch.state_link.quarantine, {})
        self.assertIn("codex", ch._local_quarantine)

    def test_a_peer_record_needs_our_own_copy(self):
        ch = channel()
        ch.state_link.quarantine["codex"] = {
            "seen_by": "Other", "message_id": 7, "chat_id": GROUP, "sender_id": PEER_ID,
            "evidence": ["ht-1"], "_writer": "other"}
        self.assertNotIn("codex", ch._quarantine_view())
        ch._inbound_evidence[(GROUP, 7)] = {"sender_id": PEER_ID, "evidence": ["ht-1"]}
        self.assertIn("codex", ch._quarantine_view())
        ch._inbound_evidence[(GROUP, 7)] = {"sender_id": 9999, "evidence": ["ht-1"]}
        self.assertNotIn("codex", ch._quarantine_view())

    def test_a_self_written_record_needs_no_message(self):
        ch = channel()
        ch.state_link.quarantine["codex"] = {
            "seen_by": "Codex", "self": True, "_writer": "codex"}
        self.assertIn("codex", ch._quarantine_view())

    def test_a_peer_cannot_forge_a_self_quarantine(self):
        ch = channel()
        ch.state_link.quarantine["codex"] = {
            "seen_by": "Codex", "self": True, "_writer": "other"}
        self.assertNotIn("codex", ch._quarantine_view())
        ch.state_link.quarantine["codex"] = {
            "seen_by": "Codex", "self": True}
        self.assertNotIn("codex", ch._quarantine_view())

    def test_the_desk_is_never_quarantined(self):
        ch = channel(desk=DESK_ID)
        ch.state_link.quarantine["deskbot"] = {
            "seen_by": "Other", "target_id": DESK_ID, "message_id": 3, "chat_id": GROUP,
            "sender_id": DESK_ID, "_writer": "other"}
        self.assertNotIn("deskbot", ch._quarantine_view())
        # The guard must hold when the record omits target_id/sender_id (#570 B2).
        ch.state_link.quarantine["deskbot"] = {
            "seen_by": "DeskBot", "self": True, "_writer": "other"}
        self.assertNotIn("deskbot", ch._quarantine_view())
        self.assertFalse(run(ch._write_quarantine("deskbot", {"self": True})))
        self.assertNotIn("deskbot", ch._quarantine_view())

    def test_a_quarantined_bot_cannot_write_quarantines(self):
        ch = channel()
        ch._local_quarantine["hermes"] = {"seen_by": "Hermes", "self": True}
        self.assertFalse(run(ch._write_quarantine("codex", {"seen_by": "Hermes"})))
        self.assertNotIn("codex", ch.state_link.quarantine)


class TestTheIngressDrop(unittest.TestCase):
    def test_a_quarantined_bots_message_is_dropped(self):
        ch = channel()
        ch._local_quarantine["codex"] = {"seen_by": "Hermes", "message_id": 1}
        run(ch.handle_event(event("hello", author_id=PEER_ID, username="Codex",
                                  is_bot=True, chat_id=GROUP, message_id=2)))
        self.assertEqual(ch._test_sender.sent, [])
        self.assertGreaterEqual(ch.stats.ignored, 1)

    def test_the_release_card_is_parsed_and_nothing_else(self):
        ch = channel()
        ch._local_quarantine["codex"] = {"seen_by": "Hermes", "message_id": 1}
        with self.assertLogs("swarmly.telegram", level="WARNING") as caught:
            run(ch.handle_event(event("RELEASE event=e1 code=123456", author_id=PEER_ID,
                                      username="Codex", is_bot=True, chat_id=GROUP,
                                      message_id=3)))
        self.assertIn("release card parsed", "\n".join(caught.output))
        self.assertEqual(ch._test_sender.sent, [])

    def test_a_quarantined_bots_control_note_is_dropped(self):
        ch = channel()
        ch._local_quarantine["codex"] = {"seen_by": "Hermes", "message_id": 1}
        envelope = Envelope(type=MessageType.NOTE, to="Hermes", intent="CONTROL", ref="x")
        text = (f"CONTROL bot.pause target=Hermes by={ADMIN_ID} "
                "at=2026-12-08T00:00:00Z state=done")
        handled = ch._handle_machine_event(
            envelope, event(text, author_id=PEER_ID, username="Codex", is_bot=True,
                            chat_id=GROUP, message_id=4))
        self.assertTrue(handled)
        self.assertFalse(ch._frozen)

    def test_a_quarantined_bots_state_write_is_dropped(self):
        ch = channel()
        ch._local_quarantine["codex"] = {"seen_by": "Hermes", "message_id": 1}
        envelope = Envelope(type=MessageType.NOTE, to="Hermes", intent="STATE", ref="x")
        handled = ch._handle_machine_event(
            envelope, event("STATE x", author_id=PEER_ID, username="Codex", is_bot=True,
                            chat_id=GROUP, message_id=5))
        self.assertTrue(handled)
        self.assertEqual(ch.state_link.on_machine_calls, 0)

    def test_a_quarantined_holder_loses_the_lease(self):
        ch = channel()
        ch._local_quarantine["codex"] = {"seen_by": "Hermes", "message_id": 1}
        ch.lease_state = lambda now=None: NS(live=lambda moment: True, holder="Codex")
        self.assertIsNone(ch.current_coordinator())


class TestTheRoutingFact(unittest.TestCase):
    def test_a_quarantined_author_is_ignored_before_any_rule(self):
        facts = routing.Facts(me="hermes", coordinator=None, linked=frozenset(),
                              quarantined=frozenset({"codex"}))
        message = routing.Message(author="codex", author_is_bot=True, author_is_admin=False,
                                  names_me=True, replies_to_me=False, handed_to_me=False)
        self.assertFalse(routing.decide(facts, message).respond)
        self.assertIn("quarantined", routing.decide(facts, message).reason)

    def test_the_store_accepts_the_key(self):
        self.assertTrue(K.valid("quarantine/codex"))
        self.assertEqual(K.owner("quarantine/codex"), K.ANYONE)
        self.assertTrue(K.may_write("quarantine/codex", "hermes", None))


class TestTheStateLink(unittest.TestCase):
    def test_write_and_refresh_round_trip(self):
        ch = channel()
        link = StateLink(ch)
        record = {"seen_by": "Hermes", "self": True}

        class Store:
            ready = True

            def __init__(self):
                self.values = {}

            async def write(self, key, value):
                self.values[key] = value
                return NS(applied=True)

            def keys(self, prefix=""):
                return [k for k in self.values if k.startswith(prefix)]

            def read(self, key):
                return self.values.get(key)

            def get(self, key):
                value = self.values.get(key)
                return NS(value=value, writer="hermes") if value is not None else None

        store = Store()
        store.log = store
        link.store = store
        self.assertTrue(run(link.write_quarantine("codex", record)))
        self.assertEqual(link.quarantine["codex"]["seen_by"], "Hermes")
        self.assertEqual(link.quarantine["codex"]["_writer"], "hermes")
        link.quarantine = {}
        link.refresh_quarantine()
        self.assertEqual(link.quarantine["codex"]["self"], True)
        self.assertEqual(link.quarantine["codex"]["_writer"], "hermes")
