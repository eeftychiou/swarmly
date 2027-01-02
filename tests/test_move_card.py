"""Tests for #949: atomic item-move cards (refusal card + 3-step picker)."""

from __future__ import annotations

import asyncio
import tempfile
import types
import unittest
from pathlib import Path

from swarmly.state import keys as K
from swarmly.state.records import Assignment, Link, Topic
from swarmly.telegram import topic_cards as cards_mod
from swarmly.telegram.owed import Row
from tests.aio import run
from tests.test_admin_inbox import callback
from tests.test_control_center import FakeBot
from tests.test_telegram_channel import ADMIN_ID, GROUP, event, make_channel, make_config


class _MemStore:
    def __init__(self, *, holds_lease: bool = True, fail_write: bool = False,
                 fail_second: bool = False):
        self.ready = True
        self._holds = holds_lease
        self.fail_write = fail_write
        self.fail_second = fail_second
        self.data: dict = {}

    def holds_lease(self) -> bool:
        return self._holds

    async def refresh(self) -> None:
        return None

    def read(self, key: str):
        return self.data.get(key)

    def keys(self, prefix: str = ""):
        return [k for k in self.data if k.startswith(prefix)]

    async def write(self, key: str, value):
        if self.fail_write:
            return types.SimpleNamespace(applied=False, reason="simulated failure")
        self.data[key] = value
        return types.SimpleNamespace(applied=True, reason="")

    async def write_many(self, items):
        if self.fail_write:
            return [types.SimpleNamespace(applied=False, reason="batch failed") for _ in items]
        if self.fail_second and len(items) == 2:
            self.data[items[0][0]] = items[0][1]
            return [
                types.SimpleNamespace(applied=True, reason=""),
                types.SimpleNamespace(applied=False, reason="second write CAS failed"),
            ]
        out = []
        for k, v in items:
            self.data[k] = v
            out.append(types.SimpleNamespace(applied=True, reason=""))
        return out


def _shown(channel):
    """What the admin was shown after a press: card edits and notices."""
    out = [str(edit.get("text") or "") for edit in getattr(channel.bot, "edits", [])]
    out += [str(m.get("text") or "") for m in getattr(channel._test_sender, "sent", [])]
    return "\n".join(out)


class MoveCardTests(unittest.TestCase):
    def _channel(self, *, tmp=None, limits=None, store=None):
        extra = {"state": {"dir": str(tmp)}} if tmp else {}
        cfg = make_config(limits=limits or {}, **extra)
        if tmp:
            cfg.source_path = Path(tmp) / "config.yaml"
        ch = make_channel(cfg)
        ch.bot = FakeBot(shared_pin=True)
        ch.state_link.store = store or _MemStore()
        ch.topics.remember(GROUP, 41, "Swarmly Theme 4")
        ch.topics.remember(GROUP, 42, "Admin Inbox Work")
        ch.topics.remember(GROUP, 43, "Other Topic")
        return ch

    def _seed_topic(self, store: _MemStore, tid: int, title: str, *,
                    phase: str = "review", assignee: str = "antigravity",
                    with_pr: bool = True) -> None:
        t = Topic(topic_id=tid, chat_id=GROUP, title=title, status="open",
                  opened_by="claudebot", opened_at="2026-12-23T00:00:00Z")
        t.links.append(Link(
            id="L1", provider="github", kind="issue",
            ref="https://github.com/eeftychiou/swarmly/issues/946",
            role="work", title="Admin inbox", status="open", phase=phase,
            phase_at="2026-12-23T01:00:00Z",
            assignees=[Assignment(agent=assignee, role="developer",
                                  assigned_by="claudebot",
                                  assigned_at="2026-12-23T01:00:00Z")],
            added_by="claudebot", added_at="2026-12-23T00:00:00Z",
            updated_by="claudebot", updated_at="2026-12-23T01:00:00Z",
        ))
        if with_pr:
            t.links.append(Link(
                id="L2", provider="github", kind="pr",
                ref="https://github.com/eeftychiou/swarmly/pull/955",
                role="work", title="Fix #946 slice 3", status="open", phase="review",
                phase_at="2026-12-23T01:00:00Z",
                added_by="claudebot", added_at="2026-12-23T00:00:00Z",
                updated_by="claudebot", updated_at="2026-12-23T01:00:00Z",
            ))
        store.data[K.topic(tid)] = t.to_dict()

    def test_refusal_card_posted_on_duplicate_work_link_and_moves_atomically(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _MemStore()
            self._seed_topic(store, 41, "Swarmly Theme 4")
            ch = self._channel(tmp=tmp, store=store, limits={"admin_inbox_topic_id": 50})
            owed = ch.owed_store()
            owed.save_all([Row(kind="progress", item="#946", debtor="antigravity",
                               owes="progress on #946", topic="tg-41")])

            # Active turn running in old topic 41 is surfaced before confirming
            class _FakeTurn:
                def done(self):
                    return False

            fut = _FakeTurn()
            ch._turns.add(fut)
            ch._turn_keys[fut] = (GROUP, 41)

            # Bot's LINK: #946 as work in topic 42 is refused -> full MOVE card in the
            # requesting topic 42, one short link in Admin inbox 50 (#1006)
            card = run(ch._post_move_refusal_card(
                GROUP, 42, 41, "https://github.com/eeftychiou/swarmly/issues/946", "Admin inbox"))
            self.assertIsNotNone(card)
            self.assertEqual(card.thread_id, 42)
            self.assertTrue(card.turn_running)
            self.assertIsNone(card.pointer_message_id)
            card_msgs = [m for m in ch.bot.sent
                         if m.get("message_thread_id") == 42
                         and m.get("text", "").startswith("ℹ️")
                         or (m.get("message_thread_id") == 42 and m.get("reply_markup"))]
            self.assertTrue(card_msgs)
            card_msg = card_msgs[-1]
            self.assertIn("Swarmly Theme 4", card_msg["text"])
            self.assertIn("A turn is currently running", card_msg["text"])
            self.assertNotIn("topic 41", card_msg["text"].lower())
            inbox_msgs = [m for m in ch.bot.sent if m.get("message_thread_id") == 50]
            self.assertEqual(len(inbox_msgs), 1)
            self.assertNotIn("reply_markup", inbox_msgs[0])
            self.assertIn("move", inbox_msgs[0]["text"])
            self.assertIn("/42/", inbox_msgs[0]["text"])

            # Deduplicates open refusal card
            card_dup = run(ch._post_move_refusal_card(
                GROUP, 42, 41, "https://github.com/eeftychiou/swarmly/issues/946", "Admin inbox"))
            self.assertEqual(card_dup.id, card.id)

            # Non-admin cannot tap Move here
            cb_bad, ans_bad = callback(cards_mod.callback_data("mv_go", card.id), user=99999)
            run(ch._on_aiogram_callback(cb_bad))
            self.assertIn("admin", ans_bad[0].lower())
            self.assertTrue(card.is_open)

            # Card survives restart
            ch2 = self._channel(tmp=tmp, store=store, limits={"admin_inbox_topic_id": 50})
            self.assertIn(card.id, ch2._topic_cards)

            # Admin taps Move here -> atomic move + owed row + both topics notified
            cb_go, ans_go = callback(cards_mod.callback_data("mv_go", card.id))
            run(ch2._on_aiogram_callback(cb_go))
            self.assertTrue(ans_go, "the press was not answered")
            self.assertIn("moved", _shown(ch2).lower())

            # Second tap does nothing
            cb_again, ans_again = callback(cards_mod.callback_data("mv_go", card.id))
            run(ch2._on_aiogram_callback(cb_again))
            self.assertIn("already handled", ans_again[0].lower())

            # Old topic 41 has reference links only; new topic 42 has work links with phase + assignees
            old_t = Topic.from_dict(store.read(K.topic(41)))
            new_t = Topic.from_dict(store.read(K.topic(42)))
            self.assertTrue(all(l.role == "reference" for l in old_t.links))
            new_issue = next(l for l in new_t.links if l.kind == "issue")
            new_pr = next(l for l in new_t.links if l.kind == "pr")
            self.assertEqual(new_issue.role, "work")
            self.assertEqual(new_issue.phase, "review")
            self.assertEqual([a.agent for a in new_issue.assignees], ["antigravity"])
            self.assertEqual(new_pr.role, "work")

            # Owed row moved from tg-41 to tg-42
            rows = owed.load()
            self.assertEqual(rows[0].topic, "tg-42")

            # Both topics got one-line notices naming each other by title
            texts = [m["text"] for m in ch2._test_sender.sent]
            self.assertTrue(any("Admin Inbox Work" in t and "Moved" in t for t in texts))
            self.assertTrue(any("Swarmly Theme 4" in t and "Moved" in t for t in texts))
            # The inbox link for the finished move is retired (#1006)
            self.assertNotIn(f"card:{card.id}", ch2._inbox_links)

    def test_three_step_picker_from_topic_work_items(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _MemStore()
            self._seed_topic(store, 41, "Swarmly Theme 4", with_pr=False)
            store.data[K.topic(43)] = Topic(
                topic_id=43, chat_id=GROUP, title="Target Alpha", status="open",
                opened_by="claudebot", opened_at="2026-12-23T00:00:00Z").to_dict()
            ch = self._channel(tmp=tmp, store=store)

            # Admin starts from /topic (no args) inside work topic 41
            card = run(ch._maybe_offer_move_card(GROUP, 41, ADMIN_ID))
            self.assertIsNotNone(card)
            self.assertEqual(card.move_stage, "pick_item")

            # Stale stage guard: mv_go / mv_tgt rejected during pick_item
            cb_early, ans_early = callback(cards_mod.callback_data("mv_go", card.id))
            run(ch._on_aiogram_callback(cb_early))
            self.assertIn("no longer active", ans_early[0].lower())

            # Step 1: pick item 0
            cb1, _ = callback(cards_mod.callback_data("mv_item", card.id, "0"))
            run(ch._on_aiogram_callback(cb1))
            self.assertEqual(card.move_stage, "pick_target")

            # Picker survives restart at pick_target stage
            ch_restarted = self._channel(tmp=tmp, store=store)
            self.assertEqual(ch_restarted._topic_cards[card.id].move_stage, "pick_target")

            # Active turn in old topic 41 sets turn_running on picker confirm
            class _FakeTurn:
                def done(self):
                    return False

            fut = _FakeTurn()
            ch_restarted._turns.add(fut)
            ch_restarted._turn_keys[fut] = (GROUP, 41)

            # Step 2: pick target 0 (Target Alpha)
            cb2, _ = callback(cards_mod.callback_data("mv_tgt", card.id, "0"))
            run(ch_restarted._on_aiogram_callback(cb2))
            self.assertEqual(ch_restarted._topic_cards[card.id].move_stage, "confirm")
            self.assertTrue(ch_restarted._topic_cards[card.id].turn_running)
            self.assertIn(
                "A turn is currently running",
                ch_restarted._topic_card_text(ch_restarted._topic_cards[card.id]))

            # Step 3: confirm move
            cb3, ans3 = callback(cards_mod.callback_data("mv_go", card.id))
            run(ch_restarted._on_aiogram_callback(cb3))
            self.assertTrue(ans3, "the press was not answered")
            self.assertIn("moved", _shown(ch_restarted).lower())
            self.assertEqual(
                Topic.from_dict(store.read(K.topic(43))).links[0].role, "work")
            self.assertEqual(
                Topic.from_dict(store.read(K.topic(41))).links[0].role, "reference")

    def test_cross_project_refused_and_failed_save_changes_neither_topic(self):
        with tempfile.TemporaryDirectory() as tmp:
            # Cross-project refusal
            store = _MemStore()
            self._seed_topic(store, 41, "Proj A Topic", with_pr=False)
            ch = self._channel(tmp=tmp, store=store)
            ch.router.project_for = lambda cid, tid, include_disabled=True: (
                types.SimpleNamespace(key="proj_a") if tid == 41
                else types.SimpleNamespace(key="proj_b") if tid == 42 else None
            )
            ok, msg, _ = run(ch.state_link.move_work_item(
                41, 42, "https://github.com/eeftychiou/swarmly/issues/946", by="admin"))
            self.assertFalse(ok)
            self.assertIn("different projects", msg.lower())
            self.assertEqual(Topic.from_dict(store.read(K.topic(41))).links[0].role, "work")
            self.assertIsNone(store.read(K.topic(42)))

            # Partial batch failure rolls back first write -> neither topic changes
            store_fail = _MemStore(fail_second=True)
            self._seed_topic(store_fail, 41, "Swarmly Theme 4", with_pr=False)
            ch_fail = self._channel(tmp=tmp, store=store_fail)
            ok2, msg2, _ = run(ch_fail.state_link.move_work_item(
                41, 42, "https://github.com/eeftychiou/swarmly/issues/946", by="admin"))
            self.assertFalse(ok2)
            self.assertIn("neither topic was changed", msg2.lower())
            self.assertEqual(
                Topic.from_dict(store_fail.read(K.topic(41))).links[0].role, "work")
            self.assertIsNone(store_fail.read(K.topic(42)))

            # First write fails, second write applies on new target (tgt_raw=None) -> target rolled back
            class _FirstFailStore(_MemStore):
                async def write_many(self, items):
                    self.data[items[1][0]] = items[1][1]
                    return [
                        types.SimpleNamespace(applied=False, reason="first write CAS failed"),
                        types.SimpleNamespace(applied=True, reason=""),
                    ]

            store_ff = _FirstFailStore()
            self._seed_topic(store_ff, 41, "Swarmly Theme 4", with_pr=False)
            ch_ff = self._channel(tmp=tmp, store=store_ff)
            ok3, msg3, _ = run(ch_ff.state_link.move_work_item(
                41, 42, "https://github.com/eeftychiou/swarmly/issues/946", by="admin"))
            self.assertFalse(ok3)
            self.assertIn("neither topic was changed", msg3.lower())
            self.assertEqual(
                Topic.from_dict(store_ff.read(K.topic(41))).links[0].role, "work")
            self.assertIsNone(store_ff.read(K.topic(42)))

    def test_facts_changed_and_link_as_reference_and_leave_there(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _MemStore()
            self._seed_topic(store, 41, "Swarmly Theme 4", phase="development", with_pr=False)
            ch = self._channel(tmp=tmp, store=store)

            # Facts changed: expected_phase mismatch refuses move
            card_fc = run(ch._post_move_refusal_card(
                GROUP, 42, 41, "https://github.com/eeftychiou/swarmly/issues/946", "Admin inbox"))
            card_fc.expected_phase = "review"
            cb_fc, ans_fc = callback(cards_mod.callback_data("mv_go", card_fc.id))
            run(ch._on_aiogram_callback(cb_fc))
            self.assertTrue(ans_fc, "the press was not answered")
            self.assertIn("facts changed", _shown(ch).lower())
            self.assertEqual(Topic.from_dict(store.read(K.topic(41))).links[0].role, "work")

            # Link as reference
            card_ref = run(ch._post_move_refusal_card(
                GROUP, 43, 41, "https://github.com/eeftychiou/swarmly/issues/946", "Admin inbox"))
            cb_ref, ans_ref = callback(cards_mod.callback_data("mv_ref", card_ref.id))
            run(ch._on_aiogram_callback(cb_ref))
            self.assertTrue(ans_ref, "the press was not answered")
            self.assertIn("reference", _shown(ch).lower())
            self.assertEqual(
                Topic.from_dict(store.read(K.topic(43))).links[0].role, "reference")
            self.assertEqual(
                Topic.from_dict(store.read(K.topic(41))).links[0].role, "work")

            # Leave it there (dismiss)
            card_dis = run(ch._post_move_refusal_card(
                GROUP, 42, 41, "https://github.com/eeftychiou/swarmly/issues/946", "Admin inbox"))
            cb_dis, ans_dis = callback(cards_mod.callback_data("dismiss", card_dis.id))
            run(ch._on_aiogram_callback(cb_dis))
            self.assertTrue(ans_dis, "the press was not answered")
            self.assertIn("dismissed", _shown(ch).lower())
            self.assertEqual(card_dis.state, cards_mod.DISMISSED)

            # Target closed refuses move
            store.data[K.topic(43)]["status"] = "closed"
            ok_closed, msg_closed, _ = run(ch.state_link.move_work_item(
                41, 43, "https://github.com/eeftychiou/swarmly/issues/946", by="admin"))
            self.assertFalse(ok_closed)
            self.assertIn("closed", msg_closed.lower())

            # Item unlinked -> facts changed refuses move
            store.data[K.topic(41)]["links"] = []
            ok_unlinked, msg_unlinked, _ = run(ch.state_link.move_work_item(
                41, 42, "https://github.com/eeftychiou/swarmly/issues/946", by="admin"))
            self.assertFalse(ok_unlinked)
            self.assertIn("facts changed", msg_unlinked.lower())

    def test_end_to_end_activations_refused_link_bare_topic_and_topics_at_bot(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _MemStore()
            self._seed_topic(store, 41, "Swarmly Theme 4", with_pr=False)
            ch = self._channel(tmp=tmp, store=store, limits={"admin_inbox_topic_id": 50})
            ch.current_coordinator = lambda *a, **kw: "Hermes"

            # 1. End-to-end refused LINK: #946 as work in topic 42 via note_reply
            async def _do_note_reply():
                ch.state_link.note_reply(
                    GROUP, 42,
                    "LINK: https://github.com/eeftychiou/swarmly/issues/946 as work")
                for task in list(getattr(ch.state_link, "_tasks", ())):
                    await task

            run(_do_note_reply())
            sent_42 = [m["text"] for m in ch._test_sender.sent]
            self.assertTrue(any("is open work in «Swarmly Theme 4»" in t for t in sent_42), sent_42)
            self.assertFalse(any("tracked in topic 41" in t for t in sent_42), sent_42)
            self.assertTrue(any(
                c.kind == cards_mod.MOVE and c.is_open for c in ch._topic_cards.values()))

            # 2. Bare /topic in work topic 41 posts MOVE_PICK card
            async def _do_topic_cmd():
                await ch.handle_event(event(
                    "/topic", author_id=ADMIN_ID, is_bot=False, thread_id=41))
                for task in list(getattr(ch, "_self_tasks", ())):
                    await task

            run(_do_topic_cmd())
            pick_cards = [c for c in ch._topic_cards.values() if c.kind == cards_mod.MOVE_PICK]
            self.assertEqual(len(pick_cards), 1)

            # 3. /topics@HermesBot in work topic 41 posts MOVE_PICK card
            async def _do_topics_at_bot():
                await ch.handle_event(event(
                    "/topics@HermesBot", author_id=ADMIN_ID, is_bot=False, thread_id=41))
                for task in list(getattr(ch, "_self_tasks", ())):
                    await task

            run(_do_topics_at_bot())
            pick_cards = [c for c in ch._topic_cards.values() if c.kind == cards_mod.MOVE_PICK]
            self.assertEqual(len(pick_cards), 2)


if __name__ == "__main__":
    unittest.main()
