"""Acceptance tests for #1006: Admin inbox holds only links to outstanding admin actions."""

from __future__ import annotations

import asyncio
import tempfile
import time
import types
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from swarmly.telegram import approval_card as ac
from swarmly.state import keys as K
from swarmly.telegram import topic_cards as tc
from swarmly.telegram.owed import Row
from tests.aio import run
from tests.test_admin_inbox import callback
from tests.test_control_center import FakeBot
from tests.test_telegram_channel import ADMIN_ID, GROUP, event, make_channel, make_config
from tests.test_topic_cards import flatten


class RecordingBot(FakeBot):
    """FakeBot that records sent message ids, deletions, edits and strips."""

    def __init__(self):
        super().__init__(shared_pin=True)
        self.sent_ids = []
        self.deleted = []
        self.strips = []
        self.delete_refusals = 0

    async def send_message(self, **kwargs):
        msg = await super().send_message(**kwargs)
        self.sent_ids.append(msg.message_id)
        return msg

    async def delete_message(self, **kwargs):
        if self.delete_refusals > 0:
            self.delete_refusals -= 1
            raise RuntimeError("Bad Request: message can't be deleted")
        self.deleted.append((int(kwargs["chat_id"]), int(kwargs["message_id"])))
        return True

    async def edit_message_reply_markup(self, **kwargs):
        self.strips.append(kwargs)

    async def edit_message_text(self, **kwargs):
        self.edits.append(kwargs)
        return types.SimpleNamespace(message_id=kwargs.get("message_id"))


class InboxLinkTests(unittest.TestCase):
    def _channel(self, *, tmp="", limits=None, projects=None):
        lim = {"general_turns": "allow", "min_seconds_between_messages": 0}
        if limits:
            lim.update(limits)
        extra = {"state": {"dir": tmp}} if tmp else {}
        cfg = make_config(limits=lim, projects=projects or {}, **extra)
        if tmp:
            cfg.source_path = Path(tmp) / "config.yaml"
        ch = make_channel(cfg, adapter=ScriptedReply())
        ch.bot = RecordingBot()
        return ch

    @staticmethod
    def _project(key="app"):
        return types.SimpleNamespace(
            key=key, repo=f"org/{key}", topics=[(None, 42)], home_coordination=False,
            home_topic=42, enabled=True)

    def _post_item_card(self, ch, items, *, thread=42, project="app"):
        before = set(ch._topic_cards)
        run(ch.post_monitoring_card(
            project=self._project(project), kind=tc.APPROVAL, items=list(items),
            repo=f"org/{project}", chat_id=GROUP, thread_id=thread))
        new = set(ch._topic_cards) - before
        self.assertEqual(len(new), 1)
        return ch._topic_cards[next(iter(new))]

    def _inbox_sent(self, ch):
        return [m for m in ch.bot.sent if m.get("message_thread_id") == 50]

    def test_new_github_item_card_in_home_topic_with_one_link_in_inbox(self):
        ch = self._channel(limits={"admin_inbox_topic_id": 50})
        card = self._post_item_card(ch, ["#1001 Fix the widget (issue)"])
        self.assertEqual(card.thread_id, 42)
        card_msgs = [i for i, m in enumerate(ch.bot.sent)
                     if m.get("message_thread_id") == 42]
        self.assertEqual(len(card_msgs), 1)
        card_mid = ch.bot.sent_ids[card_msgs[0]]
        inbox = self._inbox_sent(ch)
        self.assertEqual(len(inbox), 1)
        text = inbox[0]["text"]
        self.assertIn('app #1001: approve new issue "Fix the widget"', text)
        self.assertIn(f"/42/{card_mid}", text)
        self.assertNotIn("reply_markup", inbox[0])
        self.assertIn(f"card:{card.id}", ch._inbox_links)
        # Tapping Approve finishes the card and deletes the inbox link
        link_mid = ch.bot.sent_ids[[i for i, m in enumerate(ch.bot.sent)
                                    if m.get("message_thread_id") == 50][0]]
        buttons = flatten(ch.bot.sent[card_msgs[0]]["reply_markup"])
        approve = [data for label, data in buttons if label.startswith("Approve")][0]
        cb, _ans = callback(approve)
        run(ch._on_aiogram_callback(cb))
        self.assertTrue(card.state == tc.HANDLED)
        self.assertIn((GROUP, link_mid), ch.bot.deleted)
        self.assertEqual(ch._inbox_links, {})

    def test_multi_item_link_shows_only_open_items_until_all_decided(self):
        ch = self._channel(limits={"admin_inbox_topic_id": 50})
        card = self._post_item_card(
            ch, ["#11 First issue (issue)", "#12 Second issue (issue)"])
        inbox_idx = [i for i, m in enumerate(ch.bot.sent)
                     if m.get("message_thread_id") == 50][0]
        link_mid = ch.bot.sent_ids[inbox_idx]
        buttons = flatten(ch.bot.sent[0]["reply_markup"])
        approve_11 = [data for label, data in buttons if label.startswith("Approve #11")][0]
        dismiss_12 = [data for label, data in buttons if label.startswith("Dismiss #12")][0]

        cb, _ = callback(approve_11)
        run(ch._on_aiogram_callback(cb))
        # Link stays, edited to show only the remaining item
        self.assertIn(f"card:{card.id}", ch._inbox_links)
        edits = [kw for kw in ch.bot.edits
                 if kw.get("message_id") == link_mid]
        self.assertTrue(edits, ch.bot.edits)
        self.assertNotIn("First issue", edits[-1]["text"])
        self.assertIn("Second issue", edits[-1]["text"])

        cb, _ = callback(dismiss_12)
        run(ch._on_aiogram_callback(cb))
        self.assertEqual(card.state, tc.HANDLED)
        self.assertIn((GROUP, link_mid), ch.bot.deleted)
        self.assertEqual(ch._inbox_links, {})

    def test_protected_path_card_in_pr_topic_and_link_removed_on_dismiss_and_typed_approve(self):
        with TemporaryDirectory() as tmp:
            ch = self._channel(tmp=tmp, limits={"admin_inbox_topic_id": 50})
            ch._work_place = lambda: (GROUP, 42)
            req = ac.Request(
                repo="eeftychiou/swarmly", head="a" * 40, branch="b", subject="sub",
                files=("AGENTS.md",), number=10, title="Test PR", asked_by="Antigravity")
            card = run(ch._post_approval_card(req))
            self.assertEqual(card.thread_id, 42)
            link_idx = [i for i, m in enumerate(ch.bot.sent)
                        if m.get("message_thread_id") == 50][0]
            link_mid = ch.bot.sent_ids[link_idx]
            self.assertIn("approve protected-path push", ch.bot.sent[link_idx]["text"])
            self.assertIn("/42/", ch.bot.sent[link_idx]["text"])
            run(ch._dismiss_card(req.key, presser=str(ADMIN_ID)))
            self.assertIn((GROUP, link_mid), ch.bot.deleted)
            self.assertEqual(ch._inbox_links, {})

            # A fresh commit gets a fresh card and link; typed /approve removes the link
            req2 = ac.Request(
                repo="eeftychiou/swarmly", head="b" * 40, branch="c", subject="second",
                files=("docs/telegram/PROTOCOL.md",), number=11, title="Second PR",
                asked_by="Antigravity")
            card2 = run(ch._post_approval_card(req2))
            link2_idx = [i for i, m in enumerate(ch.bot.sent)
                         if m.get("message_thread_id") == 50][-1]
            link2_mid = ch.bot.sent_ids[link2_idx]
            run(ch._handle_approve(event(
                f"/approve eeftychiou/swarmly#11 {'b' * 40}", author_id=ADMIN_ID,
                username="admin", is_bot=False, thread_id=42)))
            self.assertIn((GROUP, link2_mid), ch.bot.deleted)
            self.assertEqual(ch._inbox_links, {})
            self.assertTrue(card2.extra.get("approved_at"))

    def test_release_card_stays_full_in_inbox_and_is_deleted_when_acted_on(self):
        ch = self._channel(limits={"admin_inbox_topic_id": 50})
        req = ac.release_request(f"{GROUP}:1", ["codex"], asked_by="Hermes", at=time.time())
        sent_idx = len(ch.bot.sent)
        # Posted as a full card in the inbox (no topic of its own)
        run(ch.bot.send_message(
            chat_id=GROUP, message_thread_id=50, text="🔓 Quarantine release",
            reply_markup={"inline_keyboard": [[{"text": "Approve", "callback_data":
                                                ac.callback_data(req)}]]}))
        card = ac.Card(request=req, chat_id=GROUP, thread_id=50,
                       message_id=ch.bot.sent_ids[sent_idx], posted_at=time.time())
        ch._approval_cards[req.key] = card
        ch._save_approval_cards()
        ch._quarantine_cards = {req.event: {"code_hash": "x", "alias": "hermes",
                                            "at": time.time(),
                                            "message_id": card.message_id}}
        run(ch._sync_admin_inbox())
        # No separate inbox link; the card itself stays as the one action
        self.assertEqual(ch._inbox_links, {})
        run(ch._dismiss_card(req.key, presser=str(ADMIN_ID)))
        self.assertIn((GROUP, card.message_id), ch.bot.deleted)
        # An expired release card in the inbox is cleared without a tap
        ch._quarantine_cards = {req.event: {"code_hash": "x", "alias": "hermes",
                                            "at": time.time() - ch.RELEASE_CODE_TTL - 5,
                                            "message_id": 779}}
        card2 = ac.Card(request=req, chat_id=GROUP, thread_id=50, message_id=778,
                        posted_at=time.time())
        ch._approval_cards[req.key] = card2
        run(ch._sync_admin_inbox(now=time.time()))
        self.assertIn((GROUP, 778), ch.bot.deleted)

    def test_forced_delete_failure_edits_done_and_retries_until_deleted(self):
        with TemporaryDirectory() as tmp:
            ch = self._channel(tmp=tmp, limits={"admin_inbox_topic_id": 50})
            ch.bot.delete_refusals = 3
            card = self._post_item_card(ch, ["#21 One issue (issue)"])
            link_idx = [i for i, m in enumerate(ch.bot.sent)
                        if m.get("message_thread_id") == 50][0]
            link_mid = ch.bot.sent_ids[link_idx]
            buttons = flatten(ch.bot.sent[0]["reply_markup"])
            approve = [data for label, data in buttons if label.startswith("Approve")][0]
            cb, _ = callback(approve)
            run(ch._on_aiogram_callback(cb))
            # Delete refused: message is edited to show it is done, not left as a request
            self.assertIn(f"card:{card.id}", ch._inbox_links)
            self.assertTrue(ch._inbox_links[f"card:{card.id}"].get("delete_pending"))
            done_edits = [kw for kw in ch.bot.edits
                          if kw.get("message_id") == link_mid]
            self.assertTrue(done_edits)
            self.assertIn("Done", done_edits[-1]["text"])
            self.assertNotIn("approve new issue", done_edits[-1]["text"])
            # The sweep retries the delete (a second refusal keeps it pending)...
            run(ch._sync_admin_inbox())
            self.assertIn(f"card:{card.id}", ch._inbox_links)
            # ...and a later sweep deletes it once Telegram accepts
            run(ch._sync_admin_inbox())
            self.assertIn((GROUP, link_mid), ch.bot.deleted)
            self.assertEqual(ch._inbox_links, {})

    def test_release_card_delete_refusal_edits_done_and_is_retried(self):
        with TemporaryDirectory() as tmp:
            ch = self._channel(tmp=tmp, limits={"admin_inbox_topic_id": 50})
            req = ac.release_request(f"{GROUP}:2", ["codex"], asked_by="Hermes",
                                     at=time.time())
            run(ch.bot.send_message(
                chat_id=GROUP, message_thread_id=50, text="🔓 Quarantine release",
                reply_markup={"inline_keyboard": [[{"text": "Approve",
                                                    "callback_data": ac.callback_data(req)}]]}))
            mid = ch.bot.sent_ids[-1]
            card = ac.Card(request=req, chat_id=GROUP, thread_id=50,
                           message_id=mid, posted_at=time.time())
            ch._approval_cards[req.key] = card
            ch._quarantine_cards = {req.event: {"code_hash": "x", "alias": "hermes",
                                                "at": time.time(), "message_id": mid}}
            ch.bot.delete_refusals = 1
            run(ch._dismiss_card(req.key, presser=str(ADMIN_ID)))
            # Delete refused: the full card is edited done and kept for retry
            edits = [kw for kw in ch.bot.edits if kw.get("message_id") == mid]
            self.assertTrue(edits)
            self.assertIn("Dismissed", edits[-1]["text"])
            self.assertIn(f"legacy:{GROUP}:{mid}", ch._inbox_links)
            # The next inbox sync retries and deletes it
            run(ch._sync_admin_inbox())
            self.assertIn((GROUP, mid), ch.bot.deleted)
            self.assertEqual(ch._inbox_links, {})

    def test_closed_or_merged_items_remove_the_link_without_a_tap(self):
        with TemporaryDirectory() as tmp:
            ch = self._channel(tmp=tmp, limits={"admin_inbox_topic_id": 50})
            card = self._post_item_card(
                ch, ["#31 Open issue (issue)", "#32 Closing issue (issue)"])
            link_idx = [i for i, m in enumerate(ch.bot.sent)
                        if m.get("message_thread_id") == 50][0]
            link_mid = ch.bot.sent_ids[link_idx]
            state = {"#31": "open", "#32": "closed"}
            ch.owed_item_reader = lambda repo, label: state.get(label, "open")
            run(ch._sync_admin_inbox(check_github=True))
            self.assertIn(f"card:{card.id}", ch._inbox_links)
            self.assertNotIn("#32", str(ch._inbox_links[f"card:{card.id}"]["text"]))
            self.assertEqual(card.item_states.get("1"), "closed")
            state["#31"] = "closed"
            run(ch._sync_admin_inbox(check_github=True))
            self.assertIn((GROUP, link_mid), ch.bot.deleted)
            self.assertEqual(ch._inbox_links, {})
            self.assertEqual(card.state, tc.HANDLED)
            # The closed state was persisted with the card across a reload
            reloaded = ch._load_topic_cards()[card.id]
            self.assertEqual(reloaded.item_states.get("1"), "closed")

    def test_partially_closed_multi_item_card_drops_closed_buttons_and_refuses_taps(self):
        with TemporaryDirectory() as tmp:
            ch = self._channel(tmp=tmp, limits={"admin_inbox_topic_id": 50})
            card = self._post_item_card(
                ch, ["#61 Still open (issue)", "#62 Closed item (issue)"])
            state = {"#61": "open", "#62": "closed"}
            ch.owed_item_reader = lambda repo, label: state.get(label, "open")
            run(ch._sync_admin_inbox(check_github=True))
            # The closed item's row loses its buttons; the open item keeps its buttons
            labels = [label for label, _data in
                      flatten({"inline_keyboard": tc.keyboard(card)})]
            self.assertTrue(any("#61" in label for label in labels), labels)
            self.assertFalse(any("#62" in label for label in labels), labels)
            # A stale tap on the closed item is refused and does not overwrite its state
            stale = tc.callback_data("approve", card.id, "1")
            cb, answered = callback(stale)
            run(ch._on_aiogram_callback(cb))
            self.assertIn("already handled", answered[0].lower())
            self.assertEqual(card.item_states.get("1"), "closed")
            # Tapping the still-open item works normally
            open_btn = [data for label, data in flatten({"inline_keyboard": tc.keyboard(card)})
                        if label.startswith("Approve #61")][0]
            cb, _ = callback(open_btn)
            run(ch._on_aiogram_callback(cb))
            self.assertEqual(card.item_states.get("0"), "approved")

    def test_all_items_closed_or_merged_marks_card_handled_in_one_pass(self):
        ch = self._channel(limits={"admin_inbox_topic_id": 50})
        card = self._post_item_card(
            ch, ["#71 First (issue)", "#72 Second (issue)"])
        state = {"#71": "closed", "#72": "merged"}
        ch.owed_item_reader = lambda repo, label: state.get(label, "open")
        self.assertTrue(ch._absorb_github_closed_items(card))
        self.assertEqual(card.state, tc.HANDLED)
        self.assertEqual(card.item_states, {"0": "closed", "1": "merged"})

    def test_merged_protected_pr_card_link_removed_without_a_tap(self):
        ch = self._channel(limits={"admin_inbox_topic_id": 50})
        ch._work_place = lambda: (GROUP, 42)
        req = ac.Request(
            repo="eeftychiou/swarmly", head="c" * 40, branch="b", subject="sub",
            files=("AGENTS.md",), number=12, title="Merged PR", asked_by="Antigravity")
        card = run(ch._post_approval_card(req))
        link_idx = [i for i, m in enumerate(ch.bot.sent)
                    if m.get("message_thread_id") == 50][0]
        link_mid = ch.bot.sent_ids[link_idx]
        ch.approval_state_reader = lambda repo, num: "merged"
        run(ch._sync_admin_inbox(check_github=True))
        self.assertIn((GROUP, link_mid), ch.bot.deleted)
        self.assertEqual(ch._inbox_links, {})
        self.assertTrue(card.stale)

    def test_move_card_link_removed_when_item_no_longer_open_work(self):
        from tests.test_move_card import _MemStore
        with TemporaryDirectory() as tmp:
            store = _MemStore()
            ch = self._channel(tmp=tmp, limits={"admin_inbox_topic_id": 50})
            ch.state_link.store = store
            ch.topics.remember(GROUP, 41, "Swarmly Theme 4")
            ch.topics.remember(GROUP, 42, "Requesting Topic")
            # Item no longer open work in owner topic -> card closes and link is deleted
            card = run(ch._post_move_refusal_card(
                GROUP, 42, 41, "https://github.com/eeftychiou/swarmly/issues/946",
                "Admin inbox"))
            self.assertEqual(card.thread_id, 42)
            link_idx = [i for i, m in enumerate(ch.bot.sent)
                        if m.get("message_thread_id") == 50][0]
            link_mid = ch.bot.sent_ids[link_idx]
            self.assertIn(f"card:{card.id}", ch._inbox_links)
            run(ch._sync_admin_inbox())
            self.assertIn((GROUP, link_mid), ch.bot.deleted)
            self.assertEqual(ch._inbox_links, {})
            self.assertEqual(card.state, tc.HANDLED)

    def test_no_admin_inbox_bound_keeps_cards_as_today(self):
        ch = self._channel()
        card = self._post_item_card(ch, ["#41 Plain issue (issue)"])
        self.assertTrue(all(m.get("message_thread_id") != 50 for m in ch.bot.sent))
        self.assertEqual(ch._inbox_links, {})
        req = ac.Request(
            repo="eeftychiou/swarmly", head="d" * 40, branch="b", subject="sub",
            files=("AGENTS.md",), number=13, title="No inbox", asked_by="Antigravity")
        ch._work_place = lambda: (GROUP, 42)
        approval = run(ch._post_approval_card(req))
        self.assertEqual(approval.thread_id, 42)
        self.assertEqual(ch._inbox_links, {})
        self.assertFalse(any(m.get("message_thread_id") == 50 for m in ch.bot.sent))

    def test_upgrade_keeps_live_release_cards_in_the_inbox_not_the_origin_topic(self):
        with TemporaryDirectory() as tmp:
            ch = self._channel(tmp=tmp, limits={"admin_inbox_topic_id": 50})
            req = ac.release_request(f"{GROUP}:9", ["codex"], asked_by="Hermes",
                                     at=time.time())
            live = ac.Card(request=req, chat_id=GROUP, thread_id=50, message_id=910,
                           posted_at=time.time(),
                           extra={"origin_chat_id": GROUP, "origin_thread_id": 42,
                                  "pointer_message_id": 911})
            ch._approval_cards[req.key] = live
            ch._quarantine_cards = {req.event: {"code_hash": "x", "alias": "hermes",
                                                "at": time.time(), "message_id": 910}}
            ch.bot.sent.clear()
            ch.bot.sent_ids.clear()
            ch.bot.deleted.clear()
            run(ch._sync_admin_inbox())
            # The live release card stays a full card in the Admin inbox (not moved to
            # origin topic 42 and not deleted)
            self.assertEqual((live.chat_id, live.thread_id, live.message_id),
                             (GROUP, 50, 910))
            self.assertEqual(ch.bot.sent, [])
            self.assertNotIn((GROUP, 910), ch.bot.deleted)
            self.assertEqual(ch._inbox_links, {})
            self.assertTrue(ch._inbox_links_upgraded)

    def test_upgrade_clears_finished_and_summary_and_links_still_open_actions(self):
        with TemporaryDirectory() as tmp:
            ch = self._channel(tmp=tmp, limits={"admin_inbox_topic_id": 50})
            # Old summary card in the inbox
            old = tc.Card(id="owed1", kind=tc.OWED, chat_id=GROUP, thread_id=50,
                          message_id=900, text="📋 Admin owed", created_at=1.0)
            ch._topic_cards[old.id] = old
            ch._admin_owed_card_id = old.id
            # A finished approval card left in the inbox
            finished = tc.Card(id="fin1", kind=tc.APPROVAL, chat_id=GROUP, thread_id=50,
                               message_id=901, project="app", repo="org/app",
                               items=["#50 Closed (issue)"], state=tc.HANDLED,
                               created_at=1.0)
            ch._topic_cards[finished.id] = finished
            # A still-open topic-choice card left in the inbox; its source topic is 42
            choice = tc.Card(id="ch1", kind=tc.CHOICE, chat_id=GROUP, thread_id=50,
                             message_id=902, project="app", title="Choice",
                             brief="brief", source_chat_id=GROUP,
                             source_thread_id=42, created_at=1.0)
            ch._topic_cards[choice.id] = choice
            # A live approval card left in the inbox with its origin topic 43
            req = ac.Request(
                repo="eeftychiou/swarmly", head="e" * 40, branch="b", subject="sub",
                files=("AGENTS.md",), number=14, title="Open approval",
                asked_by="Antigravity")
            live = ac.Card(request=req, chat_id=GROUP, thread_id=50, message_id=903,
                           posted_at=time.time(),
                           extra={"origin_chat_id": GROUP, "origin_thread_id": 43,
                                  "pointer_message_id": 904})
            ch._approval_cards[req.key] = live
            ch.bot.sent.clear()
            ch.bot.sent_ids.clear()
            ch.bot.deleted.clear()
            run(ch._sync_admin_inbox())

            deleted_ids = {mid for _chat, mid in ch.bot.deleted}
            self.assertTrue({900, 901, 902, 903}.issubset(deleted_ids), ch.bot.deleted)
            # Both still-open actions now live in their own topics and have inbox links
            self.assertEqual(choice.thread_id, 42)
            self.assertEqual(live.thread_id, 43)
            inbox = [m for m in ch.bot.sent if m.get("message_thread_id") == 50]
            self.assertEqual(len(inbox), 2, ch.bot.sent)
            self.assertTrue(any("choose topic" in m["text"] for m in inbox))
            self.assertTrue(any("approve protected-path push" in m["text"] for m in inbox))
            self.assertTrue(any(f"card:{choice.id}" in k for k in ch._inbox_links))
            self.assertTrue(any(f"approval:{live.key}" in k for k in ch._inbox_links))
            self.assertTrue(ch._inbox_links_upgraded)
            self.assertEqual(ch._topic_cards["owed1"].state, tc.HANDLED)

    def test_upgrade_links_an_open_card_already_in_its_own_topic(self):
        with TemporaryDirectory() as tmp:
            ch = self._channel(tmp=tmp, limits={"admin_inbox_topic_id": 50})
            old = tc.Card(id="pre1", kind=tc.APPROVAL, chat_id=GROUP, thread_id=42,
                          message_id=950, project="app", repo="org/app",
                          items=["#55 Old open issue (issue)"], state=tc.OPEN,
                          owner="Hermes", created_at=1.0)
            ch._topic_cards[old.id] = old
            ch._save_topic_cards()
            run(ch._sync_admin_inbox())
            inbox = [m for m in ch.bot.sent if m.get("message_thread_id") == 50]
            self.assertEqual(len(inbox), 1)
            self.assertIn("app #55: approve new issue \"Old open issue\"",
                          inbox[0]["text"])
            self.assertIn("/42/950", inbox[0]["text"])
            self.assertTrue(ch._inbox_links_upgraded)

    def test_restart_keeps_one_link_no_duplicate(self):
        with TemporaryDirectory() as tmp:
            ch = self._channel(tmp=tmp, limits={"admin_inbox_topic_id": 50})
            card = self._post_item_card(ch, ["#51 Restart issue (issue)"])
            run(ch._sync_admin_inbox())
            first_links = len([m for m in ch.bot.sent
                               if m.get("message_thread_id") == 50])
            ch2 = self._channel(tmp=tmp, limits={"admin_inbox_topic_id": 50})
            self.assertIn(f"card:{card.id}", ch2._inbox_links)
            run(ch2._sync_admin_inbox())
            self.assertEqual([m for m in ch2.bot.sent
                              if m.get("message_thread_id") == 50], [])
            self.assertEqual(first_links, 1)

    def test_superseded_local_card_link_is_retired(self):
        with TemporaryDirectory() as tmp:
            ch = self._channel(tmp=tmp, limits={"admin_inbox_topic_id": 50})
            card = self._post_item_card(ch, ["#61 Superseded issue (issue)"])
            card.home_coordination = True
            ch._topic_cards[card.id] = card
            ch._save_topic_cards()
            rec = {"id": card.id, "state": "superseded", "project": "app",
                   "repo": "org/app", "chat_id": GROUP, "thread_id": 42,
                   "items": list(card.items), "owner": "Hermes",
                   "created_at": 1.0, "updated_at": 2.0}
            ch._home_card_record = lambda cid: rec if cid == card.id else None
            link_idx = [i for i, m in enumerate(ch.bot.sent)
                        if m.get("message_thread_id") == 50][0]
            link_mid = ch.bot.sent_ids[link_idx]
            run(ch._sync_admin_inbox())
            self.assertIn((GROUP, link_mid), ch.bot.deleted)
            self.assertEqual(ch._inbox_links, {})
            self.assertEqual(card.state, tc.HANDLED)
            # A successor card gets its own single link; the old link is not duplicated
            successor = self._post_item_card(ch, ["#62 Successor issue (issue)"])
            self.assertEqual(len(ch._inbox_links), 1)
            self.assertIn(f"card:{successor.id}", ch._inbox_links)


class ScriptedReply:
    def __init__(self):
        self.seen = []

    def transcript_roots(self):
        return []

    def accepts_explicit_username_delivery(self):
        return False

    async def respond(self, message):
        self.seen.append(message)
        from swarmly.telegram.adapters.base import AdapterReply
        return AdapterReply(text="noted", ok=True)


class TypedDecisionLinkTests(unittest.IsolatedAsyncioTestCase):
    async def test_typed_approval_and_unapproval_retire_or_update_the_card_link(self):
        from tests.test_issue_approval_cards_971 import make_env, _issue, TOPIC, REPO
        from swarmly.telegram import topic_cards as cards_mod
        with tempfile.TemporaryDirectory() as tmp:
            channel, watcher, client, adapter, _group = await make_env(tmp)
            channel._admin_inbox_thread_id = 50
            channel.bot = RecordingBot()
            project = channel.effective_projects()["app"]
            await channel.post_monitoring_card(
                project=project, kind="approval",
                items=["#70 Typed issue (issue)", "#71 Other issue (issue)"],
                repo=REPO, chat_id=GROUP, thread_id=TOPIC)
            card = next(c for c in channel._topic_cards.values()
                        if c.kind == cards_mod.APPROVAL)
            inbox = [i for i, m in enumerate(channel.bot.sent)
                     if m.get("message_thread_id") == 50]
            self.assertEqual(len(inbox), 1)
            link_mid = channel.bot.sent_ids[inbox[0]]

            await channel.handle_event(event(
                "approve #70", author_id=ADMIN_ID, username="admin", is_bot=False,
                message_id=1, thread_id=TOPIC))
            await asyncio.sleep(0)
            self.assertEqual(card.item_states.get("0"), "approved")
            self.assertIn(f"card:{card.id}", channel._inbox_links)
            edits = [kw for kw in channel.bot.edits
                     if kw.get("message_id") == link_mid]
            self.assertTrue(edits)
            self.assertNotIn("#70", edits[-1]["text"])
            self.assertIn("#71", edits[-1]["text"])

            await channel.handle_event(event(
                "unapprove #71", author_id=ADMIN_ID, username="admin", is_bot=False,
                message_id=2, thread_id=TOPIC))
            await asyncio.sleep(0)
            self.assertEqual(card.item_states.get("1"), "dismissed")
            self.assertIn((GROUP, link_mid), channel.bot.deleted)
            self.assertEqual(channel._inbox_links, {})

    async def test_choose_topic_keeps_link_until_the_choice_is_made(self):
        from tests.test_issue_approval_cards_971 import make_env, TOPIC, REPO
        from swarmly.telegram import topic_cards as cards_mod
        from swarmly.state.records import Topic, Link
        with tempfile.TemporaryDirectory() as tmp:
            channel, _watcher, _client, _adapter, _group = await make_env(tmp)
            channel._admin_inbox_thread_id = 50
            channel.bot = RecordingBot()
            project = channel.effective_projects()["app"]
            project.home_coordination = True
            channel._home_card_enforced = lambda *args, **kwargs: False
            # A project topic the admin can pick
            stamp = "2026-12-25T00:00:00Z"
            await channel.state_link.store.write(K.topic(43), Topic(
                topic_id=43, chat_id=GROUP, title="Existing Work", status="open",
                opened_by="claudebot", opened_at=stamp,
                links=[Link(id="L1", provider="github", kind="issue",
                            ref=f"https://github.com/{REPO}/issues/90",
                            role="reference", title="Choose issue", status="open",
                            added_by="claudebot", added_at=stamp,
                            updated_by="claudebot", updated_at=stamp)]).to_dict())
            project.topics = [(None, TOPIC), (None, 43)]
            await channel.post_monitoring_card(
                project=project, kind="approval",
                items=["#90 Choose issue (issue)"], repo=REPO,
                chat_id=GROUP, thread_id=TOPIC)
            card = next(c for c in channel._topic_cards.values()
                        if c.kind == cards_mod.APPROVAL)
            link_idx = [i for i, m in enumerate(channel.bot.sent)
                        if m.get("message_thread_id") == 50][0]
            link_mid = channel.bot.sent_ids[link_idx]
            card_msgs = [m for m in channel.bot.sent
                         if m.get("message_thread_id") == TOPIC
                         and "reply_markup" in m]
            buttons = flatten(card_msgs[-1]["reply_markup"])
            choose = [data for label, data in buttons
                      if label.startswith("Choose topic") or label.startswith("Topic")][0]
            cb, _ = callback(choose)
            await channel._on_aiogram_callback(cb)
            await asyncio.sleep(0)
            # The item is approved, but the admin still has to pick the topic
            self.assertIn(f"card:{card.id}", channel._inbox_links)
            pick = next(c for c in channel._topic_cards.values()
                        if c.kind == cards_mod.TOPIC_PICK)
            edits = [kw for kw in channel.bot.edits
                     if kw.get("message_id") == link_mid]
            self.assertTrue(edits)
            self.assertIn("choose topic", edits[-1]["text"])

            pick_msgs = [m for m in channel.bot.sent
                         if m.get("message_thread_id") == TOPIC
                         and "reply_markup" in m]
            pick_buttons = flatten(pick_msgs[-1]["reply_markup"])
            pick_existing = [data for label, data in pick_buttons
                             if label.startswith("Use")][0]
            cb, _ = callback(pick_existing)
            await channel._on_aiogram_callback(cb)
            await asyncio.sleep(0)
            self.assertEqual(pick.state, cards_mod.HANDLED)
            self.assertIn((GROUP, link_mid), channel.bot.deleted)
            self.assertEqual(channel._inbox_links, {})

    async def test_inbox_link_message_has_no_buttons_and_starts_no_turn(self):
        from tests.test_issue_approval_cards_971 import make_env, TOPIC, REPO
        from swarmly.telegram import topic_cards as cards_mod
        with tempfile.TemporaryDirectory() as tmp:
            channel, _watcher, _client, adapter, _group = await make_env(tmp)
            channel._admin_inbox_thread_id = 50
            channel.bot = RecordingBot()
            safe = ScriptedReply()
            channel._adapter_for = lambda chat, thread: safe
            channel.adapter = safe
            project = channel.effective_projects()["app"]
            await channel.post_monitoring_card(
                project=project, kind="approval",
                items=["#80 No turn issue (issue)"], repo=REPO,
                chat_id=GROUP, thread_id=TOPIC)
            inbox = [m for m in channel.bot.sent
                     if m.get("message_thread_id") == 50]
            self.assertEqual(len(inbox), 1)
            self.assertNotIn("reply_markup", inbox[0])
            # Positive control: the same mention in the work topic reaches the model
            await channel.handle_event(event(
                "@Claude_obot approve #80", author_id=ADMIN_ID, username="admin",
                is_bot=False, message_id=8, thread_id=TOPIC))
            await asyncio.sleep(0)
            self.assertTrue(safe.seen)
            seen_before = len(safe.seen)
            # The same mention inside the inbox starts no model turn
            await channel.handle_event(event(
                "@Claude_obot approve #80", author_id=ADMIN_ID, username="admin",
                is_bot=False, message_id=9, thread_id=50))
            await asyncio.sleep(0)
            self.assertEqual(len(safe.seen), seen_before)


if __name__ == "__main__":
    unittest.main()
