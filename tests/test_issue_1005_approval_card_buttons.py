"""Acceptance tests for #1005: approval-card buttons say which item they act on.

The card for new GitHub items lists every item, then one row of buttons per item. Before
this change every row said just Approve / Dismiss (or Approve / Choose topic / Dismiss), so
with several items the admin could not tell which row belonged to which issue, and
"Choose topic" was cut off on a phone. The tests drive the public card/keyboard paths and
check the labels before and after one item is handled, an already-posted card, and the
other multi-item cards (including those routed to the Admin inbox).
"""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest

from swarmly.state import approvals as approvals_mod
from swarmly.telegram import topic_cards as cards_mod
from tests.test_issue_approval_cards_971 import _issue, make_env
from tests.test_telegram_channel import ADMIN_ID
from tests.test_topic_cards import callback, flatten


def _labels(markup):
    return [label for label, _data in flatten(markup)]


def _rows(markup):
    rows = markup["inline_keyboard"] if isinstance(markup, dict) else markup.inline_keyboard
    out = []
    for row in rows:
        out.append([getattr(button, "text", button.get("text") if isinstance(button, dict)
                            else None)
                    for button in row])
    return out


def _tap_by_label(channel, markup, label):
    """Return the callback data of the button whose visible label is exactly *label*."""
    for text, data in flatten(markup):
        if text == label:
            return data
    raise AssertionError(f"no button labelled {label!r} in {_labels(markup)}")


class ApprovalCardKeyboardTests(unittest.TestCase):
    def _card(self, *, items, home_coordination=False, states=None):
        return cards_mod.Card(
            id="card1005", kind=cards_mod.APPROVAL, chat_id=-1001, thread_id=42,
            project="app", repo="org/app", items=list(items), text="card text",
            home_coordination=home_coordination, item_states=dict(states or {}),
            state=cards_mod.OPEN)

    def test_every_item_button_carries_its_four_digit_issue_number(self):
        items = ["#1003 First (issue)", "#1004 Second (issue)", "#1005 Third (issue)"]
        card = self._card(items=items)
        rows = cards_mod.keyboard(card)
        self.assertEqual(rows, [
            [
                {"text": "Approve #1003",
                 "callback_data": cards_mod.callback_data("approve", "card1005", "0")},
                {"text": "Dismiss #1003",
                 "callback_data": cards_mod.callback_data("dismiss", "card1005", "0")},
            ],
            [
                {"text": "Approve #1004",
                 "callback_data": cards_mod.callback_data("approve", "card1005", "1")},
                {"text": "Dismiss #1004",
                 "callback_data": cards_mod.callback_data("dismiss", "card1005", "1")},
            ],
            [
                {"text": "Approve #1005",
                 "callback_data": cards_mod.callback_data("approve", "card1005", "2")},
                {"text": "Dismiss #1005",
                 "callback_data": cards_mod.callback_data("dismiss", "card1005", "2")},
            ],
        ])

    def test_home_coordination_actions_keep_the_number_and_fit_a_phone(self):
        card = self._card(items=["#1003 First (issue)", "#1004 Second (issue)"],
                          home_coordination=True)
        rows = cards_mod.keyboard(card)
        self.assertEqual(rows, [
            [
                {"text": "Approve #1003",
                 "callback_data": cards_mod.callback_data("approve", "card1005", "0")},
                {"text": "Dismiss #1003",
                 "callback_data": cards_mod.callback_data("dismiss", "card1005", "0")},
            ],
            [
                {"text": "Choose topic #1003",
                 "callback_data": cards_mod.callback_data("choose", "card1005", "0")},
            ],
            [
                {"text": "Approve #1004",
                 "callback_data": cards_mod.callback_data("approve", "card1005", "1")},
                {"text": "Dismiss #1004",
                 "callback_data": cards_mod.callback_data("dismiss", "card1005", "1")},
            ],
            [
                {"text": "Choose topic #1004",
                 "callback_data": cards_mod.callback_data("choose", "card1005", "1")},
            ],
        ])
        # A phone-width row cannot fit three full words with a four-digit number: the
        # decision pair shares a row and the topic choice gets its own row. No label is
        # truncated and every label names the item it acts on.
        for row in rows:
            self.assertLessEqual(len(row), 2, row)
            for button in row:
                text = button["text"]
                self.assertIn("#1003" if "1003" in text else "#1004", text)
                self.assertLessEqual(len(text), len("Choose topic #1004"), text)
                self.assertNotIn("…", text)

    def test_after_an_item_is_handled_remaining_buttons_keep_their_numbers(self):
        card = self._card(
            items=["#1003 First (issue)", "#1004 Second (issue)", "#1005 Third (issue)"],
            home_coordination=True,
            states={"0": "approved", "1": "dismissed"})
        rows = cards_mod.keyboard(card)
        self.assertEqual(rows, [
            [
                {"text": "Approve #1005",
                 "callback_data": cards_mod.callback_data("approve", "card1005", "2")},
                {"text": "Dismiss #1005",
                 "callback_data": cards_mod.callback_data("dismiss", "card1005", "2")},
            ],
            [
                {"text": "Choose topic #1005",
                 "callback_data": cards_mod.callback_data("choose", "card1005", "2")},
            ],
        ])


class ApprovalCardChannelTests(unittest.IsolatedAsyncioTestCase):
    async def test_tapping_a_four_digit_card_names_the_item_before_and_after(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel, watcher, client, adapter, _group = await make_env(tmp)
            await watcher.poll_once()
            client.issues = [
                _issue(1003, "First issue"),
                _issue(1004, "Second issue"),
                _issue(1005, "Third issue"),
            ]
            await watcher.poll_once()
            self.assertEqual(len(channel.bot.sent), 1, channel.bot.sent)
            card_markup = channel.bot.sent[-1]["reply_markup"]
            self.assertEqual(_labels(card_markup), [
                "Approve #1003", "Dismiss #1003",
                "Approve #1004", "Dismiss #1004",
                "Approve #1005", "Dismiss #1005",
            ])

            approve_1004 = _tap_by_label(channel, card_markup, "Approve #1004")
            cb, answered = callback(approve_1004)
            await channel._on_aiogram_callback(cb)
            await asyncio.sleep(0)

            self.assertTrue(approvals_mod.is_approved(
                channel.state_link.store, "org/app", 1004))
            self.assertFalse(approvals_mod.is_approved(
                channel.state_link.store, "org/app", 1003))
            self.assertFalse(approvals_mod.is_approved(
                channel.state_link.store, "org/app", 1005))
            self.assertTrue(answered, "the tap was not acknowledged")
            self.assertIn("#1004", answered[0])
            self.assertIn("approv", answered[0].lower())
            self.assertEqual(len(adapter.prompts), 1)
            self.assertIn("#1004", adapter.prompts[0])

            edit = channel.bot.edits[-1]
            self.assertIn("#1004", edit["text"])
            self.assertIn("Approved", edit["text"])
            # Handled #1004 loses its row; the others keep their own numbers.
            self.assertEqual(_labels(edit["reply_markup"]), [
                "Approve #1003", "Dismiss #1003",
                "Approve #1005", "Dismiss #1005",
            ])

            dismiss_1003 = _tap_by_label(channel, edit["reply_markup"], "Dismiss #1003")
            cb, answered = callback(dismiss_1003)
            await channel._on_aiogram_callback(cb)
            await asyncio.sleep(0)
            self.assertIn("#1003", answered[0])
            self.assertIn("dismiss", answered[0].lower())
            edit = channel.bot.edits[-1]
            self.assertIn("#1003", edit["text"])
            self.assertIn("Dismissed", edit["text"])
            self.assertEqual(_labels(edit["reply_markup"]), [
                "Approve #1005", "Dismiss #1005",
            ])

    async def test_home_coordination_three_actions_are_numbered_and_tappable(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel, watcher, client, adapter, _group = await make_env(tmp)
            project = channel.effective_projects()["app"]
            project.home_coordination = True
            project.home_topic = None
            await watcher.poll_once()
            client.issues = [_issue(1003, "First issue"), _issue(1004, "Second issue")]
            await watcher.poll_once()
            markup = channel.bot.sent[-1]["reply_markup"]
            self.assertEqual(_labels(markup), [
                "Approve #1003", "Dismiss #1003", "Choose topic #1003",
                "Approve #1004", "Dismiss #1004", "Choose topic #1004",
            ])
            self.assertEqual(_rows(markup), [
                ["Approve #1003", "Dismiss #1003"],
                ["Choose topic #1003"],
                ["Approve #1004", "Dismiss #1004"],
                ["Choose topic #1004"],
            ])
            choose_1004 = _tap_by_label(channel, markup, "Choose topic #1004")
            cb, answered = callback(choose_1004)
            await channel._on_aiogram_callback(cb)
            await asyncio.sleep(0)
            self.assertTrue(approvals_mod.is_approved(
                channel.state_link.store, "org/app", 1004))
            self.assertIn("#1004", answered[0])
            self.assertIn("approv", answered[0].lower())
            # The topic picker names the same item and leaves #1003 untouched.
            picker = channel.bot.sent[-1]
            self.assertIn("#1004", picker["text"])
            self.assertFalse(approvals_mod.is_approved(
                channel.state_link.store, "org/app", 1003))
            edit = channel.bot.edits[-1]
            self.assertIn("#1004", edit["text"])
            self.assertEqual(_labels(edit["reply_markup"]), [
                "Approve #1003", "Dismiss #1003", "Choose topic #1003",
            ])

    async def test_a_card_posted_before_the_upgrade_still_works(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel, watcher, _client, _adapter, _group = await make_env(tmp)
            await watcher.poll_once()
            legacy = {
                "id": "old1005card", "kind": "approval", "chat_id": -1001234567890,
                "thread_id": 42, "message_id": 77, "title": "New items in app",
                "project": "app", "repo": "org/app",
                "items": ["#1003 First issue (issue)", "#1004 Second issue (issue)"],
                "text": "2 new GitHub item(s) in app (org/app) need the admin's "
                        "approval:\n```\n#1003 First issue (issue)\n"
                        "#1004 Second issue (issue)\n```",
                "state": "open", "item_states": {},
            }
            path = channel._topic_cards_path()
            self.assertIsNotNone(path)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({"cards": [legacy]}), encoding="utf-8")
            channel._topic_cards = channel._load_topic_cards()
            old_card = channel._topic_cards["old1005card"]
            # The old callback data (index 1 = #1004) still approves the right item.
            old_data = cards_mod.callback_data("approve", old_card.id, "1")
            answer = await channel.handle_topic_card_press(old_data, ADMIN_ID)
            self.assertIn("#1004", answer)
            self.assertIn("approv", answer.lower())
            self.assertTrue(approvals_mod.is_approved(
                channel.state_link.store, "org/app", 1004))
            self.assertFalse(approvals_mod.is_approved(
                channel.state_link.store, "org/app", 1003))
            self.assertTrue(channel.bot.edits)
            self.assertEqual(_labels(channel.bot.edits[-1]["reply_markup"]),
                             ["Approve #1003", "Dismiss #1003"])


class OtherMultiItemCardTests(unittest.TestCase):
    def test_duplicate_links_card_buttons_name_the_item_number_not_the_title(self):
        # A link title need not contain the issue number; the button must still name it.
        card = cards_mod.Card(
            id="dupes1005", kind=cards_mod.DUPLICATES, chat_id=-1001, thread_id=50,
            title="Duplicate open work links", state=cards_mod.OPEN,
            dupes=[
                {"key": None, "ref": "https://github.com/org/app/issues/1003",
                 "label": "Fix login", "topics": [
                     {"id": 41, "title": "Alpha"}, {"id": 42, "title": "Beta"}],
                 "resolved": None},
                {"key": None, "ref": "https://github.com/org/app/issues/1004",
                 "label": "Fix signup", "topics": [
                     {"id": 41, "title": "Alpha"}, {"id": 42, "title": "Beta"}],
                 "resolved": None},
            ])
        rows = cards_mod.keyboard(card)
        labels = [button["text"] for row in rows for button in row]
        self.assertTrue(labels)
        self.assertTrue(any("#1003" in text for text in labels), labels)
        self.assertTrue(any("#1004" in text for text in labels), labels)
        self.assertFalse(any("#Fix" in text for text in labels), labels)
        text = cards_mod.render_duplicates(card)
        self.assertIn("#1003", text)
        self.assertIn("#1004", text)

    def test_move_item_picker_buttons_name_each_item_number(self):
        card = cards_mod.Card(
            id="move1005", kind=cards_mod.MOVE_PICK, chat_id=-1001, thread_id=50,
            source_thread_id=41, source_text="Alpha", move_stage="pick_item",
            items=["#1003 (Fix login)", "#1004 (Fix signup)"],
            move_choices=["https://github.com/org/app/issues/1003",
                          "https://github.com/org/app/issues/1004"],
            state=cards_mod.OPEN)
        labels = [button["text"] for row in cards_mod.keyboard(card) for button in row]
        self.assertIn("#1003 (Fix login)", labels)
        self.assertIn("#1004 (Fix signup)", labels)
        self.assertIn("Cancel", labels)

    def test_admin_inbox_owed_card_refresh_is_card_level_and_text_names_items(self):
        # The Admin-owed summary card lists several owed rows but has one card-level
        # Refresh button; its text names each item, so no per-item ambiguity arises.
        card = cards_mod.Card(
            id="owed1005", kind=cards_mod.OWED, chat_id=-1001, thread_id=50,
            text="📋 **Admin owed** (2)\n• #1003: sign-off\n• #1004: decision",
            state=cards_mod.OPEN)
        rows = cards_mod.keyboard(card)
        self.assertEqual([button["text"] for row in rows for button in row],
                         ["🔄 Refresh"])
        self.assertIn("#1003", card.text)
        self.assertIn("#1004", card.text)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
