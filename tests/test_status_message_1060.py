"""Acceptance tests for #1060: the status message fits one Telegram message, stale
monitor/backlog cards close once, archive cards leave the list when Undo no longer applies,
and a length-refused edit is logged as a warning (no new timer, no model turn)."""

from __future__ import annotations

import json
import types
import unittest
from types import SimpleNamespace

from swarmly.telegram import snapshot as sn
from swarmly.telegram import topic_cards as cards_mod
from swarmly.telegram import webui
from tests.test_telegram_channel import GROUP
from swarmly.telegram.presence import Pulse
from swarmly.telegram.wire import parse_message, utf16_length
from tests.aio import run
from tests.test_presence import live_channel

NOW = 1_800_000_000.0
REPO = "org/app"


class WireBot:
    """A Telegram bot stand-in recording every send and edit."""

    def __init__(self):
        self.sent = []
        self.edits = []
        self.deleted = []
        self.next_id = 500

    async def send_message(self, **kwargs):
        self.sent.append(kwargs)
        self.next_id += 1
        return SimpleNamespace(message_id=self.next_id)

    async def edit_message_text(self, **kwargs):
        self.edits.append(kwargs)
        return SimpleNamespace(message_id=kwargs.get("message_id"))

    async def delete_message(self, **kwargs):
        self.deleted.append(kwargs)


def _channel_with_cards(count=40):
    channel = live_channel()
    channel.presence_clock = lambda: NOW
    channel._wall = lambda: NOW
    channel._clock = lambda: NOW
    channel.bot = WireBot()
    channel._sender = None
    channel.owed_item_reader = lambda _repo, _label: "open"
    for index in range(count):
        card = cards_mod.Card(
            id=f"card{index:02d}",
            kind=cards_mod.MONITOR if index % 2 else cards_mod.BACKLOG,
            chat_id=GROUP, thread_id=None, message_id=100 + index,
            title=f"Card {index:02d} — a long stale summary",
            repo=REPO, items=[f"#{index + 1} Open item {index} (issue)"],
            text=f"Card {index:02d} — a long stale summary",
            created_at=1000.0 + index,
        )
        channel._topic_cards[card.id] = card
    channel._save_topic_cards = lambda: None
    return channel


class StatusMessageFitTests(unittest.TestCase):
    def test_40_open_cards_fit_one_message_and_are_edited_not_reposted(self):
        channel = _channel_with_cards(40)
        channel._pulse_message = lambda: (GROUP, None, 55)
        run(channel._heartbeat_tick(now=NOW))
        self.assertEqual(channel.bot.sent, [],
                         "a beat posted instead of editing the status message")
        self.assertEqual(len(channel.bot.edits), 1, channel.bot.edits)
        edited = channel.bot.edits[0]["text"]
        self.assertLessEqual(utf16_length(edited), 4096,
                             "the edited status message exceeded one Telegram message")
        run(channel._heartbeat_tick(now=NOW + 120))
        self.assertEqual(channel.bot.sent, [],
                         "a beat posted a status message instead of editing")
        self.assertEqual([edit["message_id"] for edit in channel.bot.edits], [55, 55])
        payload = Pulse.from_dict(json.loads(edited.split("\n\n", 1)[1]))
        status = payload.status or {}
        rows = status.get("pending_approvals") or []
        self.assertGreater(len(rows), 0, "the shortened list carried no cards")
        self.assertLess(len(rows), 40, "the shortened list still carried all 40 cards")
        self.assertEqual(status.get("pending_approvals_total"), 40)
        summaries = [str(row.get("summary") or "") for row in rows]
        self.assertTrue(any("Card 39" in text for text in summaries), summaries)
        self.assertFalse(any("Card 00" in text for text in summaries), summaries)

    def test_peers_and_dashboards_read_the_shortened_list_and_show_the_count(self):
        channel = _channel_with_cards(40)
        wire = channel._pulse_wire(channel.own_pulse(NOW))
        self.assertLessEqual(utf16_length(wire), 4096)
        _envelope, body = parse_message(wire)
        status = json.loads(body)["status"]
        rows = status.get("pending_approvals") or []
        self.assertLess(len(rows), 40)
        self.assertGreater(len(rows), 0)
        self.assertEqual(status.get("pending_approvals_total"), 40)
        peer_snap = sn.Snapshot.from_dict(status)
        self.assertEqual(getattr(peer_snap, "pending_approvals_total", None), 40)
        self.assertEqual(len(peer_snap.pending_approvals), len(rows))
        view = webui.inbox_view(now=NOW, snapshots=[peer_snap],
                                home_chat_id=GROUP, inbox_topic_id=50)
        self.assertEqual(view["bot_statuses"]["Hermes"], 40)
        self.assertEqual(len(view["cards"]), len(rows))
        self.assertEqual(view.get("hidden"), 40 - len(rows))
        self.assertIn("Inbox: 40 pending", channel.control_text(now=NOW))

    def test_snapshot_whitelists_and_round_trips_the_pending_total(self):
        snap = sn.Snapshot.from_dict({
            "alias": "Hermes", "state": "idle",
            "pending_approvals": [{
                "card_token": "tok", "kind": "monitor", "binding": "",
                "short_head": "", "status": "open", "posted_at": 1.0,
                "message_id": 2, "summary": "Card 39",
            }],
            "pending_approvals_total": 40,
        })
        self.assertEqual(getattr(snap, "pending_approvals_total", None), 40)
        again = sn.Snapshot.from_dict(snap.to_dict())
        self.assertEqual(getattr(again, "pending_approvals_total", None), 40)

    def test_fit_pulse_keeps_newest_cards_and_trims_spool_first(self):
        channel = live_channel()
        rows = [{
            "card_token": f"tok{index:02d}", "kind": "monitor", "binding": "",
            "short_head": "", "status": "open", "posted_at": float(100 - index),
            "message_id": 100 + index, "summary": "x" * 180,
        } for index in range(20)]
        pulse = Pulse(
            alias="Hermes", at=NOW, rev="abc1234",
            status={"alias": "Hermes", "state": "idle",
                    "pending_approvals": rows, "pending_approvals_total": 20,
                    "spool": {"cursor": "id", "rows": [{"d": "y" * 3000}]}})
        fitted = channel._fit_pulse_to_message(pulse)
        wire = channel._pulse_wire(fitted)
        self.assertLessEqual(utf16_length(wire), 4096)
        status = fitted.status
        self.assertEqual(status.get("pending_approvals_total"), 20)
        kept = status.get("pending_approvals") or []
        self.assertGreater(len(kept), 0)
        self.assertLess(len(kept), 20)
        self.assertEqual(kept[0]["card_token"], "tok00")
        self.assertEqual(status.get("spool", {}).get("rows"), [])

    def test_a_length_refused_edit_is_logged_as_a_warning(self):
        channel = live_channel()
        channel._ensure_pulse_topic = _none_async
        channel._pulse_message = lambda: (GROUP, None, 55)
        channel._sender = None

        class EditBot:
            async def edit_message_text(self, **kwargs):
                raise RuntimeError("Bad Request: message is too long")

            async def delete_message(self, **kwargs):
                return None

        channel.bot = EditBot()
        sent = []

        async def fake_send(text, *args, **kwargs):
            sent.append(text)
            return 99 if kwargs.get("return_message_id") else (text, None)

        channel.send = fake_send
        with self.assertLogs("swarmly.telegram", level="WARNING") as logs:
            run(channel._publish_pulse_line("STATUS PULSE " + "x" * 5000))
        self.assertTrue(any("too long" in line.lower() or "length" in line.lower()
                            for line in logs.output), logs.output)


async def _none_async():
    return None


class StaleCardTests(unittest.TestCase):
    def test_old_monitor_and_backlog_cards_for_closed_items_close_once_without_posts(self):
        channel = live_channel()
        channel.presence_clock = lambda: NOW
        channel._wall = lambda: NOW
        channel._clock = lambda: NOW
        channel.bot = WireBot()
        channel._sender = None
        channel._save_topic_cards = lambda: None
        cards = {
            "m1": cards_mod.Card(
                id="m1", kind=cards_mod.MONITOR, chat_id=GROUP, message_id=11,
                title="Old monitor", repo=REPO,
                items=["#1 Old closed issue (issue)"], text="Old monitor",
                created_at=1000.0),
            "b1": cards_mod.Card(
                id="b1", kind=cards_mod.BACKLOG, chat_id=GROUP, message_id=12,
                title="Old backlog", repo=REPO,
                items=["#2 Old merged PR (PR)"], text="Old backlog",
                created_at=1001.0),
            "m2": cards_mod.Card(
                id="m2", kind=cards_mod.MONITOR, chat_id=GROUP, message_id=13,
                title="Still open", repo=REPO,
                items=["#3 Still open issue (issue)"], text="Still open",
                created_at=1002.0),
            "m3": cards_mod.Card(
                id="m3", kind=cards_mod.MONITOR, chat_id=GROUP, message_id=14,
                title="Unparseable", repo=REPO,
                items=["not a GitHub item"], text="Unparseable",
                created_at=1003.0),
            "b2": cards_mod.Card(
                id="b2", kind=cards_mod.BACKLOG, chat_id=GROUP, message_id=15,
                title="Repo from project", repo="", project="app",
                items=["#4 Closed through project repo (issue)"],
                text="Repo from project", created_at=1004.0),
        }
        channel._topic_cards = dict(cards)
        channel.effective_projects = lambda: {
            "app": SimpleNamespace(key="app", repo=REPO)}
        asked = []

        def reader(repo, label):
            asked.append((repo, label))
            return {"#1": "closed", "#2": "merged", "#3": "open",
                    "#4": "closed"}.get(label, "open")

        channel.owed_item_reader = reader
        turns = []

        async def no_turn(message):
            turns.append(message)

        channel.adapter.respond = no_turn

        run(channel._heartbeat_tick(now=NOW))
        self.assertFalse(cards["m1"].is_open, "stale monitor card stayed open")
        self.assertFalse(cards["b1"].is_open, "stale backlog card stayed open")
        self.assertTrue(cards["m2"].is_open, "a card with an open item was closed")
        self.assertTrue(cards["m3"].is_open, "a card with unreadable items was closed")
        self.assertFalse(cards["b2"].is_open,
                         "a card without its own repo did not use its project's repo")
        card_edits = [edit for edit in channel.bot.edits
                      if edit.get("message_id") in (11, 12, 13, 14, 15)]
        self.assertEqual(sorted(edit["message_id"] for edit in card_edits),
                         [11, 12, 15],
                         "each stale card must be closed once, in place")
        self.assertEqual(turns, [], "closing stale cards ran a model turn")

        run(channel._heartbeat_tick(now=NOW + 120))
        again = [edit for edit in channel.bot.edits
                 if edit.get("message_id") in (11, 12, 13, 14, 15)]
        self.assertEqual(len(again), 3, "a closed card was edited again on the next beat")
        self.assertEqual(len(channel.bot.sent), 1,
                         "closing stale cards posted a new message for a card")
        self.assertEqual(asked.count((REPO, "#1")), 1, "closed card was re-read")
        self.assertEqual(asked.count((REPO, "#2")), 1, "closed card was re-read")
        self.assertEqual(cards["m1"].state, cards_mod.HANDLED)
        self.assertEqual(cards["b1"].state, cards_mod.HANDLED)



class ArchiveCardListTests(unittest.TestCase):
    def test_archive_card_leaves_the_list_once_undo_no_longer_applies(self):
        channel = live_channel()
        card = cards_mod.Card(
            id="a1", kind=cards_mod.ARCHIVED, chat_id=GROUP, message_id=9,
            title="Archived topics", items=["Old topic"],
            item_states={"0": "restored"},
            item_results={"0": {"topic_id": 42, "title": "Old topic",
                                "reason": "finished"}},
            created_at=1000.0)
        channel._topic_cards = {"a1": card}
        channel._save_topic_cards = lambda: None
        self.assertEqual(channel.pending_approvals_summary(), [],
                         "an archive card with no Undo left stayed in the list")
        store = types.SimpleNamespace(ready=True, read=lambda key: {"archived": False})
        channel.state_link = types.SimpleNamespace(enabled=True, store=store)
        run(channel._refresh_archive_cards(now=NOW))
        self.assertFalse(card.is_open, "archive card was not closed")
        self.assertEqual(card.state, cards_mod.HANDLED)

    def test_archive_card_stays_while_a_topic_can_still_be_undone(self):
        channel = live_channel()
        card = cards_mod.Card(
            id="a2", kind=cards_mod.ARCHIVED, chat_id=GROUP, message_id=10,
            title="Archived topics", items=["Old topic"],
            item_states={"0": "archived"},
            item_results={"0": {"topic_id": 42, "title": "Old topic",
                                "reason": "finished"}},
            created_at=1000.0)
        channel._topic_cards = {"a2": card}
        rows = channel.pending_approvals_summary()
        self.assertEqual(len(rows), 1, "an undoable archive card left the list")


if __name__ == "__main__":
    unittest.main()
