"""Spool cursor, desk ack/backfill and turn_id dedup (#701, slice 6.6)."""

from __future__ import annotations

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from swarmly.telegram import usage as us
from swarmly.telegram.adapters.base import AdapterReply
from swarmly.telegram.desk.app import DeskApp
from swarmly.telegram.desk.state import DeskState
from swarmly.telegram.presence import Pulse
from swarmly.telegram.wire import Envelope, MessageType, format_message, parse_message, utf16_length
from tests.aio import run
from tests.test_desk_state import Clock, desk_config
from tests.test_telegram_channel import (ADMIN_ID, GROUP, event, make_channel, make_config)
from tests.test_transport_enforcement import Recording

NOW = 1_800_000_000.0


def make_entry(*, alias="DeepSeek", index=0, turn_id=None, **overrides):
    values = dict(
        alias=alias, started=NOW + index, ended=NOW + index + 1.0, topic="tg-7",
        outcome=us.OK, tokens_in=100 + index, tokens_out=10 + index,
        tokens_fresh_in=80 + index, tokens_cache_read=20, tokens_cache_write=0,
        tokens_reasoning=1, cost_usd=0.01, cost_kind=us.SPEND,
        model="deepseek-chat", project="swarmly", role="developer", adapter="dsh",
        account="deepseek-api", turn_id=turn_id if turn_id is not None else f"t{index:02d}",
        cost_est_usd=0.012, price_id="dsh/deepseek-chat@2026-12-01",
    )
    values.update(overrides)
    return us.Entry(**values)


def worker_channel(tmp, *, desk=True, alias="Hermes"):
    agent = {"name": f"{alias}Bot", "alias": alias}
    config = make_config(agent=agent)
    if desk:
        config.desk = SimpleNamespace(user_id=999)
    config.source_path = Path(tmp) / "config.yaml"
    config.bus.repo = str(tmp)
    channel = make_channel(config)
    channel.presence_clock = lambda: NOW
    channel._test_presence_clock = {"t": NOW}
    ledger = us.Ledger(Path(tmp) / "usage.jsonl", alias=alias, clock=lambda: NOW)
    channel._usage_ledger = ledger
    return channel, ledger


def pulse_wire(channel, pulse):
    return format_message(
        Envelope(type=MessageType.STATUS, to="*", intent="PULSE",
                 ref=f"@{channel.config.identity.name.lstrip('@')}",
                 rev=channel._running_revision),
        json.dumps(pulse.to_dict(), sort_keys=True, separators=(",", ":")))


def desk_pulse_line(acks=None, *, alias="SwarmDeskBot", now=NOW):
    status = {"desk": True}
    if acks is not None:
        status["spool_acks"] = acks
    pulse = Pulse(alias=alias, at=now, role="desk", status=status)
    return format_message(
        Envelope(type=MessageType.STATUS, to="*", intent="PULSE",
                 ref=f"@{alias}", rev=""),
        json.dumps(pulse.to_dict(), sort_keys=True, separators=(",", ":")))


def feed_pulse(channel, line, *, author_id=999, username="SwarmDeskBot"):
    envelope, _ = parse_message(line)
    ev = event(line, author_id=author_id, username=username, is_bot=True,
               chat_id=GROUP, message_id=77)
    channel._note_peer_liveness(envelope, ev)


def worker_line_for(*, alias="DeepSeek", rows):
    pulse = Pulse(alias=alias, at=NOW, rev="abc", role="developer", term=1)
    envelope = format_message(
        Envelope(type=MessageType.STATUS, to="*", intent="PULSE", ref=f"@{alias}", rev="abc"),
        json.dumps({**pulse.to_dict(), "status": {
            "alias": alias, "state": "idle", "usage": {},
            "spool": {"cursor": rows[-1]["id"] if rows else None, "rows": rows}}}))
    return envelope


class SpoolRowTests(unittest.TestCase):
    def test_compact_wire_row_round_trips_and_generates_a_legacy_id(self):
        row = make_entry(index=3, turn_id="", tokens_cache_read=0, cost_usd=0.0)
        wire = us.to_spool_row(row)
        self.assertNotIn("alias", wire)
        self.assertTrue(wire["id"].startswith("lg_"))
        self.assertEqual(len(wire["id"]), 23)
        self.assertIn("cr", wire)
        self.assertEqual(wire["cr"], 0)
        self.assertEqual(wire["u"], 0.0)
        self.assertLess(len(json.dumps(wire, separators=(",", ":"))),
                        len(json.dumps(row.to_dict(), separators=(",", ":"))))
        decoded = us.from_spool_row(wire, alias="DeepSeek")
        self.assertEqual(decoded.alias, "DeepSeek")
        self.assertEqual(decoded.turn_id, wire["id"])
        self.assertEqual(decoded.tokens_cache_read, 0)
        self.assertEqual(decoded.cost_usd, 0.0)
        self.assertEqual(us.entry_spool_id(row), wire["id"])

    def test_unknown_and_malformed_rows_are_rejected(self):
        good = us.to_spool_row(make_entry(index=1))
        cases = [
            {**good, "zz": 1}, {"id": "x", "s": 1, "unknown": "y"},
            {k: v for k, v in good.items() if k != "id"}, {**good, "id": "x" * 65},
            {**good, "m": "m" * 129}, {**good, "u": -0.01},
            {**good, "ce": float("nan")}, {**good, "s": float("inf")},
            {**good, "n": -1}, {**good, "n": True}, {**good, "ap": "yes"},
            {**good, "alias": "Mallory"},
        ]
        for case in cases:
            with self.subTest(case=case):
                with self.assertRaises(ValueError):
                    us.from_spool_row(case, alias="DeepSeek")
        self.assertEqual(us.from_spool_row({**good, "alias": "DeepSeek"},
                                          alias="DeepSeek").alias, "DeepSeek")

    def test_spool_selection_uses_append_order_and_handles_unknown_acks(self):
        rows = [make_entry(index=i, turn_id=f"id{i}") for i in range(4)]
        self.assertEqual(us.spool_cursor(rows), "id3")
        self.assertEqual([e.turn_id for _, e in us.spool_after(rows, "id1")],
                         ["id2", "id3"])
        self.assertEqual([e.turn_id for _, e in us.spool_after(rows, "id3")], [])
        # an ack the ledger no longer holds falls back to the oldest retained row
        self.assertEqual([e.turn_id for _, e in us.spool_after(rows, "rotated")],
                         ["id0", "id1", "id2", "id3"])
        self.assertEqual([e.turn_id for _, e in us.spool_after(rows, "")],
                         ["id0", "id1", "id2", "id3"])


class TurnIdTests(unittest.TestCase):
    def channel(self, adapter):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        config = make_config(agent={"name": "DeepSeekBot", "alias": "DeepSeek"},
                             adapter={"type": "dsh"})
        config.source_path = Path(tmp.name) / "config.yaml"
        config.bus.repo = str(tmp.name)
        channel = make_channel(config, adapter=adapter)
        channel._topic_adapter = lambda workdir, suffix: adapter
        return channel

    def test_every_turn_gets_a_unique_uuid_turn_id_on_ok_and_error(self):
        import re
        channel = self.channel(Recording("ok"))
        run(channel.handle_event(event("@DeepSeekBot hi", author_id=ADMIN_ID,
                                       username="admin", is_bot=False, message_id=11)))
        first = channel.usage_ledger().entries[-1]
        self.assertRegex(first.turn_id, r"^[0-9a-f]{32}$")
        run(channel.handle_event(event("@DeepSeekBot again", author_id=ADMIN_ID,
                                       username="admin", is_bot=False, message_id=12)))
        second = channel.usage_ledger().entries[-1]
        self.assertRegex(second.turn_id, r"^[0-9a-f]{32}$")
        self.assertNotEqual(first.turn_id, second.turn_id)

        class Boom(Recording):
            async def respond(self, message):
                raise RuntimeError("boom")
        boom = self.channel(Boom("unused"))
        run(boom.handle_event(event("@DeepSeekBot crash", author_id=ADMIN_ID,
                                    username="admin", is_bot=False, message_id=13)))
        failed = boom.usage_ledger().entries[-1]
        self.assertEqual(failed.outcome, us.ERROR)
        self.assertRegex(failed.turn_id, r"^[0-9a-f]{32}$")


class DeskLedgerTests(unittest.TestCase):
    def ledger(self, path):
        from swarmly.telegram.desk.ledger import DeskLedger
        return DeskLedger(path)

    def spool(self, *rows, cursor=None):
        wires = [us.to_spool_row(row) for row in rows]
        return {"cursor": cursor if cursor is not None else (wires[-1]["id"] if wires else None),
                "rows": wires}

    def test_ingest_dedups_persists_and_never_moves_an_ack_backward(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "desk-ledger.jsonl"
            desk = self.ledger(path)
            rows = [make_entry(index=i, turn_id=f"id{i}") for i in range(3)]
            self.assertEqual(desk.ingest("DeepSeek", self.spool(*rows)), 3)
            self.assertEqual(desk.acks(), {"DeepSeek": "id2"})
            # a replayed older batch and the current batch never move the ack backward
            self.assertEqual(desk.ingest("DeepSeek", self.spool(rows[0], rows[1])), 0)
            self.assertEqual(desk.acks(), {"DeepSeek": "id2"})
            later = make_entry(index=9, turn_id="id9")
            self.assertEqual(desk.ingest("DeepSeek", self.spool(later)), 1)
            self.assertEqual(desk.acks(), {"DeepSeek": "id9"})
            self.assertEqual(desk.ingest("DeepSeek", self.spool(*rows)), 0)
            self.assertEqual(desk.acks(), {"DeepSeek": "id9"})
            del desk
            again = self.ledger(path)
            self.assertEqual([r.turn_id for r in again.rows()],
                             ["id0", "id1", "id2", "id9"])
            self.assertEqual(again.acks(), {"DeepSeek": "id9"})
            self.assertEqual(again.ingest("DeepSeek", self.spool(rows[1], rows[2])), 0)
            self.assertEqual(again.acks(), {"DeepSeek": "id9"})

    def test_a_legacy_synthetic_id_is_persisted_as_the_rows_turn_id(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "desk-ledger.jsonl"
            desk = self.ledger(path)
            legacy = make_entry(index=0, turn_id="")
            wire = us.to_spool_row(legacy)
            self.assertTrue(wire["id"].startswith("lg_"))
            self.assertEqual(desk.ingest("DeepSeek", {"cursor": wire["id"], "rows": [wire]}), 1)
            saved = json.loads(path.read_text(encoding="utf-8").splitlines()[0])
            self.assertEqual(saved["turn_id"], wire["id"])
            again = self.ledger(path)
            self.assertEqual(again.rows()[0].turn_id, wire["id"])
            self.assertEqual(again.acks(), {"DeepSeek": wire["id"]})
            self.assertEqual(again.ingest("DeepSeek", {"cursor": wire["id"], "rows": [wire]}), 0)

    def test_validation_drops_bad_rows_and_rejects_oversized_batches(self):
        with TemporaryDirectory() as tmp:
            desk = self.ledger(Path(tmp) / "desk-ledger.jsonl")
            good = us.to_spool_row(make_entry(index=0, turn_id="good"))
            bad_alias = {**good, "id": "bad-alias", "alias": "Mallory"}
            bad_cost = {**good, "id": "bad-cost", "ce": -1.0}
            bad_nan = {**good, "id": "bad-nan", "u": float("nan")}
            bad_inf = {**good, "id": "bad-inf", "u": float("inf")}
            bad_unknown = {**good, "id": "bad-key", "zz": 1}
            accepted = desk.ingest("DeepSeek", {"cursor": "good", "rows": [
                good, bad_alias, bad_cost, bad_nan, bad_inf, bad_unknown]})
            self.assertEqual(accepted, 1)
            self.assertEqual([r.turn_id for r in desk.rows()], ["good"])
            # bad rows that still carry an id advance the ack past themselves
            self.assertEqual(desk.acks(), {"DeepSeek": "bad-key"})

            too_many = us.to_spool_row(make_entry(index=1, turn_id="many"))
            got = desk.ingest("DeepSeek", {"cursor": "many", "rows": [too_many] * 11})
            self.assertEqual(got, 0)
            self.assertEqual(len(desk.rows()), 1)
            self.assertEqual(desk.acks(), {"DeepSeek": "bad-key"})

    def test_dedup_is_per_verified_sender_so_one_peer_cannot_shadow_another(self):
        with TemporaryDirectory() as tmp:
            desk = self.ledger(Path(tmp) / "desk-ledger.jsonl")
            shared = us.to_spool_row(make_entry(alias="DeepSeek", turn_id="shared-id"))
            self.assertEqual(desk.ingest("Antigravity", {"cursor": "shared-id",
                                                         "rows": [shared]}), 1)
            self.assertEqual(desk.ingest("DeepSeek", {"cursor": "shared-id",
                                                      "rows": [shared]}), 1)
            self.assertEqual(sorted((r.alias, r.turn_id) for r in desk.rows()),
                             [("Antigravity", "shared-id"), ("DeepSeek", "shared-id")])
            self.assertEqual(desk.acks(), {"Antigravity": "shared-id",
                                           "DeepSeek": "shared-id"})
            # replaying Antigravity's copy does not stall or shadow DeepSeek
            self.assertEqual(desk.ingest("Antigravity", {"cursor": "shared-id",
                                                         "rows": [shared]}), 0)
            self.assertEqual(desk.acks()["DeepSeek"], "shared-id")

    def test_a_rejected_identified_row_moves_the_ack_forward_and_survives_restart(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "desk-ledger.jsonl"
            desk = self.ledger(path)
            bad = {**us.to_spool_row(make_entry(index=0, turn_id="bad-id")),
                   "m": "x" * 200}
            good = us.to_spool_row(make_entry(index=1, turn_id="good-id"))
            self.assertEqual(desk.ingest("DeepSeek", {"cursor": "good-id",
                                                      "rows": [bad, good]}), 1)
            self.assertEqual([r.turn_id for r in desk.rows()], ["good-id"])
            self.assertEqual(desk.acks(), {"DeepSeek": "good-id"})
            # replaying the old batch never moves the ack backward
            self.assertEqual(desk.ingest("DeepSeek", {"cursor": "good-id",
                                                      "rows": [bad, good]}), 0)
            self.assertEqual(desk.acks(), {"DeepSeek": "good-id"})
            # a later bad-only batch still advances past its id and persists it
            later_bad = {**us.to_spool_row(make_entry(index=2, turn_id="bad-2")),
                         "k": "bogus"}
            self.assertEqual(desk.ingest("DeepSeek", {"cursor": "bad-2",
                                                      "rows": [later_bad]}), 0)
            self.assertEqual(desk.acks(), {"DeepSeek": "bad-2"})
            again = self.ledger(path)
            self.assertEqual([r.turn_id for r in again.rows()], ["good-id"])
            self.assertEqual(again.acks(), {"DeepSeek": "bad-2"})
            self.assertEqual(again.ingest("DeepSeek", {"cursor": "good-id",
                                                       "rows": [good]}), 0)
            self.assertEqual(again.acks(), {"DeepSeek": "bad-2"})


class WorkerSpoolTests(unittest.TestCase):
    def test_a_burst_over_ten_arrives_whole_over_later_beats(self):
        from swarmly.telegram.desk.ledger import DeskLedger
        with TemporaryDirectory() as tmp:
            channel, ledger = worker_channel(tmp)
            entries = [make_entry(index=i) for i in range(12)]
            for row in entries:
                ledger.append(row)
            desk = DeskLedger(Path(tmp) / "desk-ledger.jsonl")
            delivered = []
            acks = {}
            for _ in range(12):
                if acks:
                    feed_pulse(channel, desk_pulse_line(acks))
                pulse = channel.own_pulse(NOW)
                self.assertIn("spool", pulse.status)
                spool = pulse.status["spool"]
                self.assertEqual(spool["cursor"], entries[-1].turn_id)
                rows = spool.get("rows", [])
                self.assertLessEqual(len(rows), 10)
                self.assertGreater(len(rows), 0)
                ids = [row["id"] for row in rows]
                self.assertLessEqual(utf16_length(pulse_wire(channel, pulse)),
                                     us.SPOOL_MAX_PULSE_CHARS)
                desk.ingest("Hermes", spool)
                delivered.extend(ids)
                acks = desk.acks()
                if len(delivered) >= len(entries):
                    break
            self.assertEqual(delivered, [e.turn_id for e in entries])
            self.assertEqual([r.turn_id for r in desk.rows()],
                             [e.turn_id for e in entries])
            self.assertEqual(desk.acks(), {"Hermes": entries[-1].turn_id})

    def test_an_idle_pulse_keeps_the_cursor_but_sends_no_rows(self):
        with TemporaryDirectory() as tmp:
            channel, ledger = worker_channel(tmp)
            row = make_entry(index=0, turn_id="abc")
            ledger.append(row)
            feed_pulse(channel, desk_pulse_line({"Hermes": "abc"}))
            pulse = channel.own_pulse(NOW)
            self.assertEqual(pulse.status["spool"], {"cursor": "abc", "rows": []})

    def test_only_authenticated_desk_acks_are_read_and_malformed_ones_ignored(self):
        with TemporaryDirectory() as tmp:
            channel, ledger = worker_channel(tmp)
            entries = [make_entry(index=i, turn_id=f"id{i}") for i in range(3)]
            for row in entries:
                ledger.append(row)
            # a non-desk bot claiming an ack is ignored
            feed_pulse(channel, desk_pulse_line({"Hermes": "id1"}),
                       author_id=202, username="CodexBot")
            pulse = channel.own_pulse(NOW)
            self.assertIn("spool", pulse.status)
            self.assertEqual([r["id"] for r in pulse.status["spool"]["rows"]],
                             ["id0", "id1", "id2"])
            # a malformed map is ignored
            feed_pulse(channel, desk_pulse_line({"Hermes": 123}))
            pulse = channel.own_pulse(NOW)
            self.assertIn("spool", pulse.status)
            self.assertEqual([r["id"] for r in pulse.status["spool"]["rows"]],
                             ["id0", "id1", "id2"])
            # the authenticated desk advances the cursor
            feed_pulse(channel, desk_pulse_line({"Hermes": "id1"}))
            pulse = channel.own_pulse(NOW)
            self.assertIn("spool", pulse.status)
            self.assertEqual([r["id"] for r in pulse.status["spool"]["rows"]], ["id2"])
            # an authenticated empty map (a fresh desk ledger) clears the ack again
            feed_pulse(channel, desk_pulse_line({}))
            pulse = channel.own_pulse(NOW)
            self.assertEqual([r["id"] for r in pulse.status["spool"]["rows"]],
                             ["id0", "id1", "id2"])

    def test_controller_leader_without_desk_config_never_attaches_spool(self):
        with TemporaryDirectory() as tmp:
            channel, ledger = worker_channel(tmp, desk=False)
            ledger.append(make_entry(index=0, turn_id="abc"))
            pulse = channel.own_pulse(NOW)
            self.assertNotIn("spool", pulse.status)

    def test_the_pulse_budget_caps_rows_but_always_sends_the_cursor(self):
        with TemporaryDirectory() as tmp:
            channel, ledger = worker_channel(tmp)
            entries = [make_entry(index=i, model="m" * 120, price_id="p" * 120,
                                  project="p" * 120, topic="t" * 100, role="r" * 100)
                       for i in range(10)]
            for row in entries:
                ledger.append(row)
            pulse = channel.own_pulse(NOW)
            self.assertIn("spool", pulse.status)
            spool = pulse.status["spool"]
            self.assertEqual(spool["cursor"], entries[-1].turn_id)
            self.assertLess(len(spool.get("rows", [])), 10)
            self.assertGreater(len(spool.get("rows", [])), 0)
            self.assertLessEqual(utf16_length(pulse_wire(channel, pulse)),
                                 us.SPOOL_MAX_PULSE_CHARS)


class DeskStateIntegrationTests(unittest.TestCase):
    def test_desk_ingests_only_a_verified_sender_and_never_pulse_alias(self):
        with TemporaryDirectory() as tmp:
            desk = DeskState(desk_config(tmp), clock=Clock())
            desk.link.agent_for_handle = lambda handle: (
                "DeepSeek" if str(handle).lower() == "deepseekbot" else None)
            rows = [us.to_spool_row(make_entry(alias="DeepSeek", turn_id="id1"))]
            line = worker_line_for(alias="DeepSeek", rows=rows)
            unknown = event(line, author_id=555, username="StrangerBot", is_bot=True,
                            chat_id=GROUP, message_id=301)
            self.assertTrue(desk.on_edited_message(unknown))
            self.assertEqual(desk.ledger.rows(), [])
            self.assertEqual(desk.spool_acks(), {})
            self.assertIn("strangerbot", desk.presence.peers)     # liveness still noted
            known = event(line, author_id=777, username="DeepSeekBot", is_bot=True,
                          chat_id=GROUP, message_id=302)
            self.assertTrue(desk.on_message(known))
            self.assertEqual([r.turn_id for r in desk.ledger.rows()], ["id1"])
            self.assertEqual(desk.spool_acks(), {"DeepSeek": "id1"})

    def test_a_configured_peer_resolves_without_a_store_profile(self):
        with TemporaryDirectory() as tmp:
            desk = DeskState(desk_config(tmp), clock=Clock())
            desk.channel.config.peers = {"Reasonix": "ReasonixBot"}
            desk.link.agent_for_handle = lambda handle: None
            rows = [us.to_spool_row(make_entry(alias="Reasonix", turn_id="rid1"))]
            line = worker_line_for(alias="Reasonix", rows=rows)
            ev = event(line, author_id=888, username="ReasonixBot", is_bot=True,
                       chat_id=GROUP, message_id=304)
            self.assertTrue(desk.on_message(ev))
            self.assertEqual([r.turn_id for r in desk.ledger.rows()], ["rid1"])
            self.assertEqual(desk.spool_acks(), {"Reasonix": "rid1"})

    def test_a_configured_peer_is_not_matched_by_its_alias_name(self):
        with TemporaryDirectory() as tmp:
            desk = DeskState(desk_config(tmp), clock=Clock())
            desk.channel.config.peers = {"Codex": "CodexBot"}
            desk.link.agent_for_handle = lambda handle: None
            rows = [us.to_spool_row(make_entry(alias="Codex", turn_id="cid1"))]
            line = worker_line_for(alias="Codex", rows=rows)
            impostor = event(line, author_id=555, username="codex", is_bot=True,
                             chat_id=GROUP, message_id=305)
            self.assertTrue(desk.on_message(impostor))
            self.assertEqual(desk.ledger.rows(), [])
            real = event(line, author_id=556, username="CodexBot", is_bot=True,
                         chat_id=GROUP, message_id=306)
            self.assertTrue(desk.on_message(real))
            self.assertEqual([r.turn_id for r in desk.ledger.rows()], ["cid1"])
            self.assertEqual(desk.spool_acks(), {"Codex": "cid1"})

    def test_the_desk_pulse_carries_an_empty_ack_map_when_its_ledger_is_empty(self):
        with TemporaryDirectory() as tmp:
            desk = DeskState(desk_config(tmp), clock=Clock())
            app = DeskApp(desk_config(tmp), state=desk, serve_page=False)
            self.assertEqual(app.desk_pulse(now=NOW).status["spool_acks"], {})

    def test_edited_pulse_ingests_rows_and_the_desk_pulse_carries_acks(self):
        with TemporaryDirectory() as tmp:
            desk = DeskState(desk_config(tmp), clock=Clock())
            desk.link.agent_for_handle = lambda handle: "DeepSeek"
            rows = [us.to_spool_row(make_entry(alias="DeepSeek", turn_id="id1"))]
            line = worker_line_for(alias="DeepSeek", rows=rows)
            ev = event(line, author_id=777, username="DeepSeekBot", is_bot=True,
                       chat_id=GROUP, message_id=303)
            self.assertTrue(desk.on_edited_message(ev))
            app = DeskApp(desk_config(tmp), state=desk, serve_page=False)
            self.assertEqual(app.desk_pulse(now=NOW).status["spool_acks"],
                             {"DeepSeek": "id1"})


if __name__ == "__main__":
    unittest.main()
