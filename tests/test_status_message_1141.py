"""Acceptance tests for #1141: follow-ups from the #1140 review.

The status line is fitted to Telegram's fixed 4096-char limit regardless of
``limits.max_message_chars``; the stale-card sweep runs once per beat with the state store on;
actionable approval/release cards are listed before newer informational cards; and the
remaining edges are covered.
"""

from __future__ import annotations

import json
import tempfile
import types
import unittest
from pathlib import Path
from types import SimpleNamespace

from swarmly.state import keys as K
from swarmly.telegram import approval_card as ac
from swarmly.telegram import topic_cards as cards_mod
from swarmly.telegram.presence import Pulse
from swarmly.telegram.wire import parse_message, utf16_length
from tests.aio import run
from tests.test_presence import live_channel
from tests.test_state_store import Clock as StoreClock, FakeGroup
from tests.test_swarm_projects import _make_store_channel
from tests.test_telegram_channel import GROUP

NOW = 1_800_000_000.0
REPO = "org/app"


class RecordingBot:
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
        return None


def _fit_channel(max_message_chars=4096, *, style=None, existing=True):
    kwargs = {"max_message_chars": max_message_chars}
    if style is not None:
        kwargs["heartbeat_style"] = style
    channel = live_channel(**kwargs)
    channel.presence_clock = lambda: NOW
    channel._wall = lambda: NOW
    channel._clock = lambda: NOW
    channel.bot = RecordingBot()
    channel._sender = None
    channel._pulse_message = (lambda: (GROUP, None, 55)) if existing else (lambda: None)
    channel._save_topic_cards = lambda: None
    return channel


def _add_cards(channel, count=40):
    for index in range(count):
        card = cards_mod.Card(
            id=f"card{index:02d}",
            kind=cards_mod.MONITOR if index % 2 else cards_mod.BACKLOG,
            chat_id=GROUP, message_id=100 + index,
            title=f"Card {index:02d} — an informational card",
            repo=REPO, items=[f"#{index + 1} Open item {index} (issue)"],
            text=f"Card {index:02d} — an informational card",
            created_at=2000.0 + index,
        )
        channel._topic_cards[card.id] = card


class FitLimitTests(unittest.TestCase):
    def test_max_message_chars_above_and_below_telegram_limit_keep_rows_under_4096(self):
        for limit in (8000, 500):
            with self.subTest(max_message_chars=limit):
                channel = _fit_channel(max_message_chars=limit)
                channel.owed_item_reader = lambda _repo, _label: "open"
                _add_cards(channel, 40)
                run(channel._heartbeat_tick(now=NOW))
                self.assertEqual(len(channel.bot.edits), 1, channel.bot.edits)
                line = channel.bot.edits[0]["text"]
                self.assertLessEqual(utf16_length(line), 4096,
                                     f"max_message_chars={limit} left the line too long")
                payload = Pulse.from_dict(json.loads(line.split("\n\n", 1)[1]))
                rows = (payload.status or {}).get("pending_approvals") or []
                self.assertGreater(len(rows), 0,
                                   f"max_message_chars={limit} dropped every pending row")
                self.assertEqual((payload.status or {}).get("pending_approvals_total"), 40)

    def test_low_max_message_chars_keeps_spool_rows_too(self):
        channel = _fit_channel(max_message_chars=500)
        pulse = Pulse(
            alias="Hermes", at=NOW, rev="abc1234",
            status={"alias": "Hermes", "state": "idle",
                    "pending_approvals": [{
                        "card_token": "tok", "kind": "approval", "binding": "",
                        "short_head": "", "status": "open", "posted_at": 1.0,
                        "message_id": 2, "summary": "Approve #1"}],
                    "pending_approvals_total": 1,
                    "spool": {"cursor": "id", "rows": [{"id": "id", "s": NOW}]}})
        fitted = channel._fit_pulse_to_message(pulse)
        wire = channel._pulse_wire(fitted)
        self.assertLessEqual(utf16_length(wire), 4096)
        status = fitted.status or {}
        self.assertEqual(len(status.get("pending_approvals") or []), 1)
        self.assertEqual(len((status.get("spool") or {}).get("rows") or []), 1)

    def test_still_too_long_after_trimming_logs_a_warning(self):
        channel = _fit_channel(max_message_chars=8000)
        pulse = Pulse(
            alias="Hermes", at=NOW, rev="abc1234",
            status={"alias": "Hermes", "state": "idle",
                    "pending_approvals": [{
                        "card_token": "tok", "kind": "approval", "binding": "",
                        "short_head": "", "status": "open", "posted_at": 1.0,
                        "message_id": 2, "summary": "Approve #1"}],
                    "pending_approvals_total": 1,
                    "blob": "x" * 5000})
        with self.assertLogs("swarmly.telegram", level="WARNING") as logs:
            fitted = channel._fit_pulse_to_message(pulse)
        self.assertTrue(any("heartbeat: pulse" in line and "over" in line
                            for line in logs.output), logs.output)
        self.assertEqual((fitted.status or {}).get("pending_approvals"), [])
        self.assertEqual((fitted.status or {}).get("pending_approvals_total"), 1)


class PulsePostTests(unittest.TestCase):
    def test_pulse_post_and_repost_send_one_message_whatever_max_message_chars(self):
        for limit in (500, 1500):
            for label, style, existing in (
                    ("repost", "repost", False),
                    ("repost-replace", "repost", True),
                    ("first-post", "edit", False)):
                with self.subTest(max_message_chars=limit, path=label):
                    channel = _fit_channel(max_message_chars=limit, style=style,
                                           existing=existing)
                    channel.owed_item_reader = lambda _repo, _label: "open"
                    _add_cards(channel, 40)
                    run(channel._heartbeat_tick(now=NOW))
                    self.assertEqual(len(channel.bot.sent), 1,
                                     f"{label} at {limit} sent "
                                     f"{len(channel.bot.sent)} messages")
                    self.assertEqual(channel.bot.edits, [])
                    text = channel.bot.sent[0]["text"]
                    self.assertLessEqual(utf16_length(text), 4096)
                    self.assertIn("STATUS to=* intent=PULSE", text)
                    payload = Pulse.from_dict(json.loads(text.split("\n\n", 1)[1]))
                    rows = (payload.status or {}).get("pending_approvals") or []
                    self.assertGreater(len(rows), 0,
                                       f"{label} at {limit} kept no pending rows")
                    self.assertEqual((payload.status or {}).get(
                        "pending_approvals_total"), 40)
                    if existing:
                        self.assertEqual(len(channel.bot.deleted), 1,
                                         "repost did not delete exactly the old message")
                        self.assertEqual(channel.bot.deleted[0].get("message_id"), 55)


class SingleSweepTests(unittest.TestCase):
    def test_one_stale_card_sweep_per_beat_with_the_state_store_on(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            state_dir.mkdir()
            ws = Path(tmp) / "ws"
            ws.mkdir()
            group = FakeGroup(StoreClock())
            channel = _make_store_channel(
                tmp_dir=state_dir, alias="Hermes", bot_name="HermesBot",
                role="coordinator", group=group, peers={},
                workspace={"root": str(ws)})
            channel.is_coordinator = lambda **_kw: True
            asked = []

            def reader(repo, label):
                asked.append((repo, label))
                return "open"

            async def go():
                await channel.state_link.store.start()
                await channel.state_link.store.claim_lease(10 ** 6)
                channel._save_topic_cards = lambda: None
                channel._topic_cards["m1"] = cards_mod.Card(
                    id="m1", kind=cards_mod.MONITOR, chat_id=GROUP, message_id=13,
                    title="Open card", repo=REPO,
                    items=["#3 Still open issue (issue)"], text="Open card",
                    created_at=1000.0)
                channel.owed_item_reader = reader
                await channel._heartbeat_tick(now=group.clock())

            run(go())
            self.assertEqual(asked.count((REPO, "#3")), 1,
                             f"stale-card sweep ran {asked.count((REPO, '#3'))} times")


class EdgeTests(unittest.TestCase):
    def test_archive_card_without_topic_id_leaves_list_and_closes(self):
        channel = live_channel()
        card = cards_mod.Card(
            id="a1", kind=cards_mod.ARCHIVED, chat_id=GROUP, message_id=9,
            title="Archived topics", items=["Old topic"],
            item_states={"0": "archived"},
            item_results={"0": {"title": "Old topic", "reason": "finished"}},
            created_at=1000.0)
        channel._topic_cards = {"a1": card}
        channel._save_topic_cards = lambda: None
        self.assertEqual(channel.pending_approvals_summary(), [],
                         "an archive card with no topic_id stayed in the list")
        store = types.SimpleNamespace(ready=True, read=lambda key: {"archived": True})
        channel.state_link = types.SimpleNamespace(enabled=True, store=store)
        run(channel._refresh_archive_cards(now=NOW))
        self.assertFalse(card.is_open, "archive card without a topic_id stayed open")
        self.assertEqual(card.state, cards_mod.HANDLED)

    def test_unknown_and_404_github_states_keep_stale_card_open(self):
        channel = _fit_channel()
        for cid, number, state in (("u1", 5, None), ("u2", 6, "404")):
            channel._topic_cards[cid] = cards_mod.Card(
                id=cid, kind=cards_mod.MONITOR, chat_id=GROUP, message_id=100 + number,
                title=f"Card {cid}", repo=REPO,
                items=[f"#{number} Uncertain item (issue)"], text=f"Card {cid}",
                created_at=1000.0)
        channel.owed_item_reader = lambda _repo, label: {
            "#5": None, "#6": "404"}.get(label, "open")
        run(channel._heartbeat_tick(now=NOW))
        self.assertTrue(channel._topic_cards["u1"].is_open,
                        "an unknown GitHub state closed the card")
        self.assertTrue(channel._topic_cards["u2"].is_open,
                        "a 404 GitHub state closed the card")
        self.assertFalse([edit for edit in channel.bot.edits
                          if edit.get("message_id") in (105, 106)])

    def test_a_card_with_no_github_reader_stays_open(self):
        channel = _fit_channel()
        channel.owed_item_reader = None
        self.assertIsNone(getattr(channel.config, "github", None))
        channel._topic_cards["n1"] = cards_mod.Card(
            id="n1", kind=cards_mod.BACKLOG, chat_id=GROUP, message_id=107,
            title="No reader", repo=REPO,
            items=["#7 Closed elsewhere (issue)"], text="No reader",
            created_at=1000.0)
        run(channel._heartbeat_tick(now=NOW))
        self.assertTrue(channel._topic_cards["n1"].is_open,
                        "a card without a GitHub reader was closed")
        self.assertFalse([edit for edit in channel.bot.edits
                          if edit.get("message_id") == 107])

    def test_app_js_renders_hidden_and_pending_card_counts(self):
        script = (Path(__file__).resolve().parents[1]
                  / "swarmly" / "telegram" / "web" / "app.js").read_text(encoding="utf-8")
        self.assertIn("inbox.hidden", script)
        self.assertIn("pending cards: ", script)
        self.assertIn("more pending card(s) not listed in the pulse", script)


class ActionableOrderTests(unittest.TestCase):
    def test_an_approval_card_older_than_10_informational_cards_is_still_listed(self):
        channel = live_channel()
        channel._save_topic_cards = lambda: None
        for index in range(10):
            channel._topic_cards[f"i{index:02d}"] = cards_mod.Card(
                id=f"i{index:02d}", kind=cards_mod.MONITOR, chat_id=GROUP,
                message_id=200 + index, title=f"Info card {index}",
                repo=REPO, items=[f"#{index + 1} Open item (issue)"],
                text=f"Info card {index}", created_at=2000.0 + index)
        req = ac.Request(
            repo=REPO, head="a" * 40, branch="b", subject="Approve old PR",
            number=11, title="Approve old PR", files=("swarmly/telegram/channel.py",),
            asked_by="Antigravity")
        channel._approval_cards[req.key] = ac.Card(
            request=req, chat_id=GROUP, thread_id=50, message_id=88, posted_at=100.0)
        rows = channel.pending_approvals_summary()
        kinds = [str(row.get("kind") or "") for row in rows]
        self.assertIn("approval", kinds,
                      f"the older approval card fell into the count only: {kinds}")
        self.assertEqual(kinds[0], "approval",
                         f"actionable cards must precede informational cards: {kinds}")
        self.assertTrue(any("Approve old PR" in str(row.get("summary") or "")
                            for row in rows))


if __name__ == "__main__":
    unittest.main()
