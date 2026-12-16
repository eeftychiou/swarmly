"""Quarantine records and the ingress drop (dashboard v2 §4.3, slice 1.3a, #559)."""

from __future__ import annotations

import asyncio
import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace as NS

from swarmly.state import keys as K
from swarmly.telegram import control_press as cp
from swarmly.telegram import routing
from swarmly.telegram.presence import Pulse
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
    enabled = False

    def __init__(self) -> None:
        self.quarantine = {}
        self.quarantine_releases = {}
        self.on_machine_calls = 0
        self.writes = 0

    writer = "hermes"

    async def write_quarantine(self, alias, record):
        self.writes += 1
        self.quarantine[str(alias).lower()] = {**dict(record), "_writer": self.writer}
        return True

    async def write_quarantine_release(self, event, record):
        self.writes += 1
        self.quarantine_releases[str(event)] = dict(record)
        return True

    def on_machine(self, envelope, event):
        self.on_machine_calls += 1
        return True

    def route_facts(self, chat_id, thread_id):
        return None


class FakeScanner:
    """A honeytoken scanner that finds one decoy in any text it is given."""

    def __init__(self, hit=None):
        self.hit = hit
        self.scanned = []

    def refresh(self):
        pass

    def find(self, text, source=""):
        self.scanned.append((text, source))
        return self.hit

    def burn(self, hit):
        pass


def channel(*, desk=None, config=None):
    overrides = {"adapter": {"type": "echo", "cwd": "/tmp"}}
    if desk is not None:
        overrides["desk"] = {"user_id": desk}
        overrides["peers"] = {"Codex": "CodexBot", "DeskBot": str(desk)}
    ch = make_channel(config or make_config(**overrides))
    ch.state_link = FakeLink()
    ch.honeytokens = NS(burn=lambda hit: None, refresh=lambda: None,
                        find=lambda text, source="": None)
    ch.is_coordinator = lambda **kwargs: False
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
        ch._inbound_evidence[(GROUP, 7)] = {
            "sender_id": PEER_ID, "sender": "codex", "evidence": ["ht-1"]}
        self.assertIn("codex", ch._quarantine_view())
        other = channel()
        other.state_link.quarantine["codex"] = {
            "seen_by": "Other", "message_id": 7, "chat_id": GROUP, "sender_id": PEER_ID,
            "evidence": ["ht-1"], "_writer": "other"}
        other._inbound_evidence[(GROUP, 7)] = {
            "sender_id": 9999, "sender": "codex", "evidence": ["ht-1"]}
        self.assertNotIn("codex", other._quarantine_view())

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

    def test_a_verified_record_survives_a_delete_and_a_foreign_overwrite(self):
        ch = channel()
        ch._inbound_evidence[(GROUP, 7)] = {
            "sender_id": PEER_ID, "sender": "codex", "evidence": ["ht-1"]}
        ch.state_link.quarantine["codex"] = {
            "seen_by": "Other", "message_id": 7, "chat_id": GROUP, "sender_id": PEER_ID,
            "evidence": ["ht-1"], "_writer": "other"}
        self.assertIn("codex", ch._quarantine_view())
        del ch.state_link.quarantine["codex"]        # any bot writes None: the key is gone
        self.assertIn("codex", ch._quarantine_view())
        ch._inbound_evidence[(GROUP, 8)] = {
            "sender_id": PEER_ID, "sender": "codex", "evidence": ["ht-2"]}
        ch.state_link.quarantine["codex"] = {
            "seen_by": "Third", "message_id": 8, "chat_id": GROUP, "sender_id": PEER_ID,
            "evidence": ["ht-2"], "_writer": "third"}
        self.assertEqual(ch._quarantine_view()["codex"]["message_id"], 7)
        # The writer that verified it may still update its own record.
        ch.state_link.quarantine["codex"]["_writer"] = "other"
        self.assertEqual(ch._quarantine_view()["codex"]["message_id"], 8)

    def test_a_record_is_bound_to_the_alias_in_its_key(self):
        ch = channel()
        ch._inbound_evidence[(GROUP, 7)] = {
            "sender_id": PEER_ID, "sender": "codex", "evidence": ["ht-1"]}
        ch.state_link.quarantine["antigravity"] = {
            "seen_by": "Other", "message_id": 7, "chat_id": GROUP, "sender_id": PEER_ID,
            "evidence": ["ht-1"], "_writer": "other"}
        self.assertNotIn("antigravity", ch._quarantine_view())

    def test_a_malformed_record_cannot_stop_the_view(self):
        ch = channel()
        ch.state_link.quarantine["codex"] = {
            "chat_id": [], "message_id": 1, "seen_by": "Other", "_writer": "other"}
        ch.state_link.quarantine["antigravity"] = {
            "chat_id": GROUP, "message_id": 2, "sender_id": PEER_ID,
            "evidence": {"ht-1": 1}, "seen_by": "Other", "_writer": "other"}
        view = ch._quarantine_view()
        self.assertNotIn("codex", view)
        self.assertNotIn("antigravity", view)
        ch.state_link.quarantine["deskbot"] = {
            "self": True, "seen_by": "DeskBot", "_writer": "deskbot"}
        self.assertIn("deskbot", ch._quarantine_view())   # a good record still works

    def test_a_malformed_record_cannot_stop_routing(self):
        ch = channel()
        ch.state_link.quarantine["codex"] = {
            "chat_id": [], "message_id": 1, "seen_by": "Other", "_writer": "other"}
        ch.honeytokens = FakeScanner(FakeHit())
        run(ch.handle_event(event("hi ht-1", author_id=PEER_ID, username="Codex",
                                  is_bot=True, chat_id=GROUP, message_id=9,
                                  raw=NS(chat=NS(type="group")))))
        self.assertIn((GROUP, 9), ch._inbound_evidence)

    def test_a_second_peer_does_not_rewrite_the_same_report(self):
        ch = channel()
        ch._inbound_evidence[(GROUP, 1)] = {
            "sender_id": PEER_ID, "sender": "codex", "evidence": ["ht-1"], "at": 1}
        record = {"seen_by": "Other", "message_id": 1, "chat_id": GROUP,
                  "sender_id": PEER_ID, "evidence": ["ht-1"]}
        ch.state_link.quarantine["codex"] = {**record, "_writer": "other"}
        self.assertTrue(run(ch._write_quarantine("codex", {**record, "seen_by": "Third"})))
        self.assertEqual(ch.state_link.writes, 0)
        self.assertEqual(ch.state_link.quarantine["codex"]["seen_by"], "Other")

    def test_the_evidence_keeps_the_newest_entries(self):
        ch = channel()
        for n in range(ch._EVIDENCE_MAX + 5):
            ch._inbound_evidence[(GROUP, n)] = {"at": n}
        ch._prune_evidence()
        self.assertEqual(len(ch._inbound_evidence), ch._EVIDENCE_MAX)
        self.assertNotIn((GROUP, 4), ch._inbound_evidence)
        self.assertIn((GROUP, 5), ch._inbound_evidence)


class TestTheIngressDrop(unittest.TestCase):
    def test_a_quarantined_bots_assign_is_not_acted_on_over_telegram(self):
        ch = channel()
        ch._local_quarantine["codex"] = {"seen_by": "Hermes", "message_id": 1}
        run(ch.handle_event(event("ASSIGN: @Hermes #559 take this", author_id=PEER_ID,
                                  username="Codex", is_bot=True, chat_id=GROUP,
                                  message_id=40, raw=NS(chat=NS(type="group")))))
        self.assertEqual(ch._test_sender.sent, [])
        self.assertGreaterEqual(ch.stats.ignored, 1)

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
        # 1.4: the card is kept or ignored, never routed, and never becomes a turn.
        self.assertIn("release card", "\n".join(caught.output).lower())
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

    def test_a_quarantined_holder_is_no_round_authority(self):
        ch = channel()
        ch._local_quarantine["codex"] = {"seen_by": "Hermes", "message_id": 1}
        ch.lease_store = lambda: NS(
            state=lambda now=None: NS(live=lambda moment: True, holder="Codex", term=4))
        self.assertEqual(ch.round_authority().alias, "")


class TestTheUnaddressedScan(unittest.TestCase):
    def test_a_decoy_in_a_message_not_addressed_to_us_is_still_evidence(self):
        ch = channel()
        ch.honeytokens = FakeScanner(FakeHit())
        run(ch.handle_event(event("hello ht-1", author_id=PEER_ID, username="Codex",
                                  is_bot=True, chat_id=GROUP, message_id=9,
                                  raw=NS(chat=NS(type="group")))))
        self.assertIn((GROUP, 9), ch._inbound_evidence)
        # A peer that saw the same message writes the record; our own copy now verifies it.
        ch.state_link.quarantine["codex"] = {
            "seen_by": "Antigravity", "message_id": 9, "chat_id": GROUP,
            "sender_id": PEER_ID, "evidence": ["ht-1"], "_writer": "antigravity"}
        self.assertIn("codex", ch._quarantine_view())
        self.assertGreaterEqual(ch.stats.ignored, 1)

    def test_a_clean_unaddressed_message_is_routed_as_before(self):
        ch = channel()
        run(ch.handle_event(event("hello", author_id=PEER_ID, username="Codex",
                                  is_bot=True, chat_id=GROUP, message_id=10,
                                  raw=NS(chat=NS(type="group")))))
        self.assertEqual(ch._inbound_evidence, {})


class TestTheAlertSweep(unittest.TestCase):
    def test_only_the_addressed_bot_posts_the_alert(self):
        ch = channel()
        ch.honeytokens = FakeScanner(FakeHit())
        run(ch.handle_event(event("hello ht-1", author_id=PEER_ID, username="Codex",
                                  is_bot=True, chat_id=GROUP, message_id=20,
                                  raw=NS(chat=NS(type="group")))))
        self.assertEqual(ch._test_sender.sent, [])
        run(ch.handle_event(event("@HermesBot hello ht-1", author_id=7777,
                                  username="Antigravity", is_bot=True, chat_id=GROUP,
                                  message_id=21, raw=NS(chat=NS(type="group")))))
        self.assertEqual(len(ch._test_sender.sent), 1)
        self.assertIn("refused a message", ch._test_sender.sent[0]["text"])

    def test_a_replayed_decoy_is_announced_once(self):
        ch = channel()
        ch.honeytokens = FakeScanner(FakeHit())
        for _ in range(2):
            run(ch._honeytoken_inbound(FakeHit(), event(
                "@HermesBot ht-1", author_id=PEER_ID, username="Codex", is_bot=True,
                chat_id=GROUP, message_id=22, raw=NS(chat=NS(type="group")))))
        self.assertEqual(len(ch._test_sender.sent), 1)


class TestTheStickyHistory(unittest.TestCase):
    def test_a_record_deleted_between_views_is_still_sticky(self):
        ch = channel()
        ch._inbound_evidence[(GROUP, 7)] = {
            "sender_id": PEER_ID, "sender": "codex", "evidence": ["ht-1"], "at": 1}
        link = StateLink(ch)
        record = {"seen_by": "Other", "message_id": 7, "chat_id": GROUP,
                  "sender_id": PEER_ID, "evidence": ["ht-1"]}

        class Store:
            ready = True
            base = {}

            def keys(self, prefix=""):
                return []                 # the write and its delete happened between views

            def get(self, key):
                return None

            def read(self, key):
                return None

            def ingest(self, **kwargs):
                return True

        store = Store()
        store.ops = [NS(key="quarantine/codex", value=record, writer="other"),
                     NS(key="quarantine/codex", value=None, writer="other")]
        store.log = store
        link.store = store
        link.refresh_quarantine()
        self.assertIn("codex", ch._sticky_quarantine)
        self.assertIn("codex", ch._quarantine_view())


def _bot(alias, name, peers):
    from tests.test_telegram_channel import make_channel as _make
    ch = _make(make_config(agent={"alias": alias, "name": name}, peers=peers,
                           adapter={"type": "echo", "cwd": "/tmp"}))
    ch.state_link = FakeLink()
    ch.honeytokens = FakeScanner(FakeHit())
    ch.is_coordinator = lambda **kwargs: False
    return ch


class TestTheAlertFallback(unittest.TestCase):
    def _group(self, text, *, message_id=30, alias="Codex", author=PEER_ID):
        return event(text, author_id=author, username=alias, is_bot=True, chat_id=GROUP,
                     message_id=message_id, raw=NS(chat=NS(type="group")))

    def test_an_unaddressed_decoy_gets_one_alert_from_the_coordinator(self):
        ch = channel()
        ch.honeytokens = FakeScanner(FakeHit())
        ch.current_coordinator = lambda **kwargs: "Hermes"
        run(ch.handle_event(self._group("hello ht-1")))
        self.assertEqual(len(ch._test_sender.sent), 1)
        self.assertIn("refused a message", ch._test_sender.sent[0]["text"])

    def test_the_coordinator_stays_silent_when_another_bot_is_addressed(self):
        ch = channel()
        ch.honeytokens = FakeScanner(FakeHit())
        ch.current_coordinator = lambda **kwargs: "Hermes"
        run(ch.handle_event(self._group("@CodexBot hello ht-1")))
        self.assertEqual(ch._test_sender.sent, [])

    def test_a_reply_to_another_bot_gets_one_alert_from_that_bot(self):
        coordinator = channel()                 # Hermes, the coordinator
        coordinator.honeytokens = FakeScanner(FakeHit())
        coordinator.current_coordinator = lambda **kwargs: "Hermes"
        replied = self._group("hello ht-1", alias="Antigravity", author=7777)
        replied.replies_to_peer = "codexbot"
        run(coordinator.handle_event(replied))
        self.assertEqual(coordinator._test_sender.sent, [])
        target = _bot("Codex", "CodexBot",
                      {"Hermes": "HermesBot", "Antigravity": "AntigravityBot"})
        to_me = self._group("hello ht-1", alias="Antigravity", author=7777)
        to_me.replies_to_bot = True
        run(target.handle_event(to_me))
        self.assertEqual(len(target._test_sender.sent), 1)

    def test_a_human_peer_first_in_the_order_still_gets_one_alert(self):
        # "alice" sorts first but is a person, not a bot; Antigravity is the first clean bot.
        ch = _bot("Antigravity", "AntigravityBot",
                  {"alice": "alice", "Codex": "CodexBot", "Hermes": "HermesBot"})
        ch.current_coordinator = lambda **kwargs: None
        self.assertTrue(ch._decoy_announcer(self._group("hello ht-1")))

    def test_a_decoy_from_the_coordinator_falls_to_the_first_clean_alias(self):
        peers = {"Hermes": "HermesBot", "Codex": "CodexBot"}
        coordinator = _bot("Hermes", "HermesBot", peers)
        coordinator.current_coordinator = lambda **kwargs: "Hermes"
        decoy = self._group("hello ht-1", alias="Hermes", author=9999)
        self.assertFalse(coordinator._decoy_announcer(decoy))
        first = _bot("Antigravity", "AntigravityBot", peers)
        first.current_coordinator = lambda **kwargs: "Hermes"
        self.assertTrue(first._decoy_announcer(decoy))

    def test_a_quarantined_coordinator_falls_to_the_first_clean_alias(self):
        peers = {"Hermes": "HermesBot", "Codex": "CodexBot"}
        first = _bot("Antigravity", "AntigravityBot", peers)
        first._local_quarantine["hermes"] = {"seen_by": "Antigravity", "message_id": 1}
        first.current_coordinator = lambda **kwargs: None   # a quarantined holder yields None
        self.assertTrue(first._decoy_announcer(self._group("hello ht-1")))

    def test_a_quarantined_bot_gets_no_alert_that_it_cannot_read(self):
        ch = channel()
        ch.honeytokens = FakeScanner(FakeHit())
        ch._local_quarantine["codex"] = {"seen_by": "Hermes", "message_id": 1}
        run(ch.handle_event(self._group("hello ht-1", message_id=31)))
        self.assertEqual(ch._test_sender.sent, [])


class TestTheOwedRows(unittest.TestCase):
    def _wake(self, kind="progress"):
        return NS(row=f"{kind}:-:codex", debtor="codex", topic="tg-1", text="",
                  escalated=False)

    def test_a_quarantined_debtors_row_is_taken_over_by_the_coordinator(self):
        ch = channel()
        ch._local_quarantine["codex"] = {"seen_by": "Hermes", "message_id": 1}
        self.assertTrue(ch._may_adopt_coordinator_row(
            self._wake(), coordinator=True, now=1000.0))

    def test_a_quarantined_debtors_verdict_and_fix_rows_move_too(self):
        ch = channel()
        ch._local_quarantine["codex"] = {"seen_by": "Hermes", "message_id": 1}
        for kind in ("verdict", "fix"):
            self.assertTrue(ch._may_adopt_coordinator_row(
                self._wake(kind), coordinator=True, now=1000.0), kind)

    def test_a_clean_debtors_progress_row_is_not_taken_over(self):
        ch = channel()
        self.assertFalse(ch._may_adopt_coordinator_row(
            self._wake(), coordinator=True, now=1000.0))


class TestTheGateFile(unittest.TestCase):
    def test_the_active_quarantines_are_written_for_the_offline_gate(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_config(state={"dir": tmp})
            cfg.source_path = Path(tmp) / "config.yaml"
            ch = channel(config=cfg)
            inbound(ch)                                  # a group hit quarantines codex
            gate = Path(tmp) / ".agents" / "state" / "quarantine-gate-hermes.json"
            self.assertTrue(gate.is_file())
            written = json.loads(gate.read_text(encoding="utf-8"))
            self.assertEqual(written["quarantined"], ["codex"])
            self.assertEqual(written["signatures"], ["codex", "codexbot"])
            ch._local_quarantine["antigravity"] = {"seen_by": "Hermes", "message_id": 2}
            ch._save_quarantine()
            self.assertEqual(json.loads(gate.read_text(encoding="utf-8"))["quarantined"],
                             ["antigravity", "codex"])


    def test_the_gate_file_lists_the_same_host_aliases(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_config(state={"dir": tmp},
                              security={"host_secret": "host-secret"})
            cfg.source_path = Path(tmp) / "config.yaml"
            ch = channel(config=cfg)
            fingerprint = ch.host_fingerprint()
            ch.presence().note(Pulse(alias="Codex", at=1000.0,
                                     status={"host": fingerprint}))
            ch._local_quarantine["codex"] = {"seen_by": "Hermes", "message_id": 1}
            ch._save_quarantine()
            gate = json.loads((Path(tmp) / ".agents" / "state"
                               / "quarantine-gate-hermes.json").read_text(encoding="utf-8"))
            self.assertEqual(gate["quarantined"], ["codex", "hermes"])
            self.assertIn("codexbot", gate["signatures"])


class TestTheRestart(unittest.TestCase):
    def test_dm_records_and_decoy_evidence_survive_a_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_config(state={"dir": tmp})
            cfg.source_path = Path(tmp) / "config.yaml"
            first = channel(config=cfg)
            inbound(first)                             # group: evidence + a shared record
            inbound(first, private=True, message_id=2, alias="Antigravity")   # DM: local only
            second = channel(config=cfg)               # a restart: __init__ loads the file
            self.assertIn("antigravity", second._local_quarantine)
            self.assertEqual(second._inbound_evidence[(GROUP, 1)]["sender"], "codex")
            # The store's copy is gone with the old process; only our own evidence verifies.
            second.state_link.quarantine["codex"] = dict(first.state_link.quarantine["codex"])
            second._sticky_quarantine.clear()
            self.assertIn("codex", second._quarantine_view())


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
