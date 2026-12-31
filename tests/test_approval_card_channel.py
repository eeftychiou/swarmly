"""#674/#1025 in the transport: one card per protected push, one-tap Approve with Undo.

The card is a transport behaviour, not a helper: every press here goes through
``PressPolicy.decide`` via ``handle_control_press``, and the report arrives the way the guard
sends it -- one structured row on the drift inbox.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import types
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import mock

from swarmly.telegram import approval_card as ac
from swarmly.telegram import guard
from swarmly.telegram import channel as channel_mod
from swarmly.telegram import control_press as cp
from swarmly.telegram import drift as dr
from swarmly.telegram import governance as gov
from swarmly.telegram import merge_gate as mg
from tests.aio import run
from tests.test_control_center import FakeBot
from tests.test_telegram_channel import (ADMIN_ID, GROUP, event, make_channel, make_config)

HEAD = "95de3e0bc3af50ba13b6f3cf909c003e2519f40c"
NEW = "a" * 40
PR = 671


def request(**kw):
    data = dict(repo="eeftychiou/swarmly", head=HEAD, branch="deepseek/671-gate",
                subject="667: a pending QA pass is not a QA pass", number=PR,
                title="667: a pending QA pass is not a QA pass", author="DeepSeek",
                files=("swarmly/telegram/roles/qa-tester.md",), asked_by="DeepSeek")
    data.update(kw)
    return ac.Request(**data)


def press(data: str, user: int = ADMIN_ID, at: float = 1000.0) -> cp.Press:
    return cp.Press(user_id=user, data=data, at=at)


def approve(channel, req, *, at: float = 1000.0):
    """One tap on Approve, then let the 15 second Undo window end."""
    run(channel.handle_control_press(press(ac.callback_data(req), at=at)))
    run(channel._approvals_tick(now=at + ac.UNDO_SECONDS + 1.0))


def buttons(markup):
    """``[(label, callback_data, url)]`` per row, for either aiogram's markup or a dict."""
    rows = markup["inline_keyboard"] if isinstance(markup, dict) else markup.inline_keyboard
    out = []
    for row in rows:
        out.append([((b["text"], b.get("callback_data"), b.get("url"))
                     if isinstance(b, dict) else
                     (b.text, getattr(b, "callback_data", None), getattr(b, "url", None)))
                    for b in row])
    return out


def flat(markup):
    return [button for row in buttons(markup) for button in row]


class CardTests(unittest.TestCase):
    def channel(self):
        channel = make_channel(make_config(control={"chat_id": GROUP, "topic_id": 307}))
        channel.bot = FakeBot(shared_pin=True)
        channel.control_round = lambda: None
        return channel

    def test_one_live_card_per_commit_with_both_buttons(self):
        channel = self.channel()
        first = run(channel._post_approval_card(request()))
        again = run(channel._post_approval_card(request()))
        self.assertEqual(len(channel.bot.sent), 1)          # no second card for one commit
        self.assertEqual(first.message_id, again.message_id)
        text = channel.bot.sent[0]["text"]
        self.assertIn("eeftychiou/swarmly#671", text)
        self.assertIn("<code>95de3e0</code>", text)           # the short head, for the record
        self.assertNotIn(HEAD, text)                        # never the full sha to read or type
        self.assertIn("swarmly/telegram/roles/qa-tester.md", text)
        self.assertIn("asked by DeepSeek", text)
        rows = buttons(channel.bot.sent[0]["reply_markup"])
        found = flat(channel.bot.sent[0]["reply_markup"])
        self.assertIn(("✅ Approve", "ctl:approval:" + request().key, None), found)
        self.assertIn(("✖️ Dismiss", "ctl:approval_dismiss:" + request().key, None), found)
        self.assertIn(("🔗 View PR on GitHub", None,
                       "https://github.com/eeftychiou/swarmly/pull/671"), found)
        self.assertEqual([b[0] for b in rows[0]], ["✅ Approve", "✖️ Dismiss"])
        self.assertEqual([b[0] for b in rows[1]], ["🔗 View PR on GitHub"])

    def test_a_local_only_card_offers_no_dead_pr_button(self):
        channel = self.channel()
        run(channel._post_approval_card(request(number=0, title="", author="")))
        text = channel.bot.sent[0]["text"]
        self.assertIn("No pull request", text)
        self.assertEqual([b[0] for b in flat(channel.bot.sent[0]["reply_markup"])],
                         ["✅ Approve", "✖️ Dismiss"])

    def test_a_new_head_marks_the_old_card_stale_and_posts_a_fresh_one(self):
        channel = self.channel()
        old = run(channel._post_approval_card(request()))
        fresh = run(channel._post_approval_card(request(head=NEW)))
        self.assertEqual(len(channel.bot.sent), 2)
        self.assertTrue(old.stale)
        self.assertEqual(old.extra.get("moved_to"), NEW)
        self.assertFalse(fresh.stale)
        self.assertTrue(channel.bot.edits)                  # the old card is marked, not silent
        self.assertIn("Superseded", channel.bot.edits[-1]["text"])
        shown = [button[1] for button in flat(channel.bot.edits[-1]["reply_markup"])]
        self.assertFalse([data for data in shown if str(data or "").startswith("ctl:approval")])

    def test_the_same_commit_updates_in_place_and_gains_its_pr(self):
        channel = self.channel()
        run(channel._post_approval_card(request(number=0, title="", author="")))
        self.assertEqual(len(channel.bot.sent), 1)
        run(channel._post_approval_card(request()))
        self.assertEqual(len(channel.bot.sent), 1)          # same commit: edited, not reposted
        urls = [button[2] for button in flat(channel.bot.edits[-1]["reply_markup"])]
        self.assertIn("https://github.com/eeftychiou/swarmly/pull/671", urls)

    def test_a_card_that_cannot_be_delivered_posts_the_literal_approve_line(self):
        channel = self.channel()
        channel.bot = None
        run(channel._post_approval_card(request()))
        text = channel._test_sender.sent[-1]["text"]
        self.assertIn("could not be delivered", text)
        self.assertIn("/approve eeftychiou/swarmly#671 95de3e0", text)

    def test_a_telegram_error_also_falls_back(self):
        channel = self.channel()
        channel.bot.send_error = RuntimeError("Bad Request: chat not found")
        run(channel._post_approval_card(request()))
        text = channel._test_sender.sent[-1]["text"]
        self.assertIn("/approve eeftychiou/swarmly#671 95de3e0", text)


    def test_two_local_only_cards_keep_distinct_commit_approvals(self):
        channel = self.channel()
        one = request(number=0, head=HEAD, branch="deepseek/local-a")
        two = request(number=0, head=NEW, branch="deepseek/local-b")
        run(channel._post_approval_card(one))
        run(channel._post_approval_card(two))
        approve(channel, one)
        approve(channel, two)
        self.assertEqual(len(channel._approvals), 2)
        self.assertNotIn("eeftychiou/swarmly#0", channel._approvals)
        # A local-only entry carries no number, so once the commit is PR N the gate still
        # reads it by repo + head (the same-object-same-approval rule).
        self.assertTrue(gov.has_approval(channel._approvals, HEAD,
                                         pr_repo="eeftychiou/swarmly", pr_number=PR))
        self.assertTrue(gov.has_approval(channel._approvals, NEW,
                                         pr_repo="eeftychiou/swarmly", pr_number=PR))

    def test_the_pr_lookup_prefers_the_pr_whose_head_is_the_bound_commit(self):
        channel = self.channel()
        rows = [{"number": 12, "head": {"sha": "b" * 40, "ref": "other"}},
                {"number": PR, "head": {"sha": HEAD, "ref": "deepseek/671-gate"}}]
        done = SimpleNamespace(returncode=0, stdout=json.dumps(rows))
        with mock.patch.object(channel_mod.subprocess, "run", return_value=done):
            found = channel._approval_pr("eeftychiou/swarmly", HEAD)
        self.assertEqual(found["number"], PR)
        with mock.patch.object(channel_mod.subprocess, "run", return_value=done):
            self.assertEqual(channel._approval_pr("eeftychiou/swarmly", NEW), {})


    def test_re_pushing_an_older_head_stales_the_newer_card(self):
        """A/B/A: the revived A must be the one live card for that request, not B too."""
        channel = self.channel()
        run(channel._post_approval_card(request(head=HEAD)))
        run(channel._post_approval_card(request(head=NEW)))
        a = channel._approval_cards[request(head=HEAD).key]
        b = channel._approval_cards[request(head=NEW).key]
        self.assertTrue(a.stale)
        self.assertFalse(b.stale)
        run(channel._post_approval_card(request(head=HEAD), report_at=2000.0))
        self.assertFalse(a.stale)                   # A was pushed again, so it is live
        self.assertTrue(b.stale)                    # ... and B is superseded, not both live
        self.assertEqual([card.key for card in channel._approval_cards.values()
                          if not card.stale], [a.key])
        self.assertNotEqual(channel._approval_refusal(b.key), "")
        observed = {}
        run(channel.handle_control_press(press(ac.callback_data(request(head=NEW))),
                                         observed=observed))
        self.assertEqual(observed.get("verdict"), cp.REFUSED)


class PressTests(unittest.TestCase):
    def channel(self):
        channel = make_channel(make_config(control={"chat_id": GROUP, "topic_id": 307}))
        channel.bot = FakeBot(shared_pin=True)
        channel.control_round = lambda: None
        return channel

    def test_a_press_for_a_card_that_is_not_live_is_refused(self):
        channel = self.channel()
        observed = {}
        text = run(channel.handle_control_press(
            press("ctl:approval:0123456789abcdef"), observed=observed))
        self.assertEqual(observed.get("verdict"), cp.REFUSED)
        self.assertEqual(observed.get("reason"), cp.ACTION_REFUSED)
        self.assertIn("no longer live", text)

    def test_one_tap_writes_the_same_entry_as_approve(self):
        channel = self.channel()
        run(channel._post_approval_card(request()))
        asked = {}
        first = run(channel.handle_control_press(
            press(ac.callback_data(request())), observed=asked))
        self.assertEqual(asked.get("verdict"), cp.RUN)
        self.assertIn("Approved. Takes effect in 15 seconds", first)
        self.assertNotIn("ctl:confirm", first)
        self.assertNotIn("Tap again", first)
        self.assertEqual(channel._approvals, {})            # nothing during the window
        self.assertEqual(len(channel.bot.sent), 1)          # no separate confirm message
        run(channel._approvals_tick(now=1000.0 + ac.UNDO_SECONDS + 1.0))
        entry = channel._approvals["eeftychiou/swarmly#671"]
        self.assertEqual(entry["head"], HEAD)               # the full commit, not the branch
        self.assertEqual(entry["repo"], "eeftychiou/swarmly")
        self.assertEqual(entry["number"], PR)
        self.assertEqual(entry["approved_by"], ADMIN_ID)

        # Exactly the entry `/approve owner/repo#N <head>` records (bar the timestamp).
        other = self.channel()
        run(other._handle_approve(event(f"/approve eeftychiou/swarmly#671 {HEAD}",
                                        author_id=ADMIN_ID, username="admin",
                                        is_bot=False, message_id=11)))
        plain = other._approvals["eeftychiou/swarmly#671"]
        self.assertEqual({k: v for k, v in entry.items() if k != "approved_at"},
                         {k: v for k, v in plain.items() if k != "approved_at"})

        # The audit line names who pressed it, when, and the full head.
        sent = [row["text"] for row in channel._test_sender.sent]
        self.assertTrue(any(f"head={HEAD}" in text and f"by={ADMIN_ID}" in text
                            for text in sent), sent)

    def test_a_non_admin_press_is_refused_before_the_card_is_looked_up(self):
        channel = self.channel()
        run(channel._post_approval_card(request()))
        observed = {}
        text = run(channel.handle_control_press(
            press(ac.callback_data(request()), user=42), observed=observed))
        self.assertEqual(observed.get("reason"), cp.NOT_ADMIN)
        self.assertIn("Only the admin", text)
        self.assertEqual(channel._approvals, {})            # nothing was recorded

    def test_a_stale_card_refuses_with_the_new_head(self):
        channel = self.channel()
        run(channel._post_approval_card(request()))
        run(channel._post_approval_card(request(head=NEW)))
        observed = {}
        text = run(channel.handle_control_press(
            press(ac.callback_data(request())), observed=observed))
        self.assertEqual(observed.get("verdict"), cp.REFUSED)
        self.assertEqual(observed.get("reason"), cp.ACTION_REFUSED)
        self.assertIn("head moved to `aaaaaaa`", text)
        self.assertIn("fresh card", text)
        self.assertEqual(channel._approvals, {})

    def test_a_revoked_approval_makes_the_card_live_again(self):
        channel = self.channel()
        channel.is_coordinator = lambda now=None: True
        run(channel._post_approval_card(request()))
        approve(channel, request())
        self.assertIn("eeftychiou/swarmly#671", channel._approvals)
        reply = run(channel._handle_approve(event(
            "/approve revoke eeftychiou/swarmly#671", author_id=ADMIN_ID,
            username="admin", is_bot=False, message_id=13)))
        self.assertIn("Revoked", reply)
        card = channel._approval_cards[request().key]
        self.assertNotIn("approved_at", card.extra)
        self.assertNotIn("approve_pending", card.extra)
        self.assertNotIn("eeftychiou/swarmly#671", channel._approvals)
        # Approve is back on one tap, and its window still applies the approval.
        asked_again = {}
        run(channel.handle_control_press(press(ac.callback_data(request())),
                                         observed=asked_again))
        self.assertEqual(asked_again.get("verdict"), cp.RUN)
        self.assertEqual(channel._approvals, {})
        run(channel._approvals_tick(now=1000.0 + ac.UNDO_SECONDS + 1.0))
        self.assertIn("eeftychiou/swarmly#671", channel._approvals)

    def test_approve_list_shows_a_waiting_card_with_its_age(self):
        channel = self.channel()
        channel.is_coordinator = lambda now=None: True
        run(channel._post_approval_card(request(), now=1000.0))
        channel._test_clock["t"] = 1120.0
        reply = run(channel._handle_approve(event(
            "/approve list", author_id=ADMIN_ID, username="admin", is_bot=False,
            message_id=12)))
        self.assertIn("95de3e0", reply)
        self.assertIn("2m", reply)
        self.assertIn("live card", reply)


class ApprovalDelayAndDismissTests(unittest.TestCase):
    def channel(self, config=None):
        config = config or make_config(control={"chat_id": GROUP, "topic_id": 307})
        channel = make_channel(config)
        channel.bot = FakeBot(shared_pin=True)
        channel.control_round = lambda: None
        return channel

    def test_a_card_approved_after_a_long_delay_is_recorded(self):
        channel = self.channel()
        run(channel._post_approval_card(request(), now=1000.0))
        asked = {}
        text = run(channel.handle_control_press(
            press(ac.callback_data(request()), at=1000.0 + 6 * 3600), observed=asked))
        self.assertEqual(asked.get("verdict"), cp.RUN)
        self.assertIn("Takes effect in 15 seconds", text)
        self.assertNotIn("minute", text)                     # no short expiry promise
        self.assertEqual(channel._approvals, {})
        lunch = 1000.0 + 6 * 3600 + ac.UNDO_SECONDS + 1.0
        run(channel._approvals_tick(now=lunch))
        self.assertIn("eeftychiou/swarmly#671", channel._approvals)

    def test_a_pending_undo_window_survives_a_restart(self):
        with TemporaryDirectory() as tmp:
            config = make_config(control={"chat_id": GROUP, "topic_id": 307})
            config.source_path = Path(tmp) / "config.yaml"
            config.state.dir = tmp
            channel = self.channel(config)
            run(channel._post_approval_card(request(), now=1000.0))
            asked = {}
            run(channel.handle_control_press(press(ac.callback_data(request())),
                                             observed=asked))
            self.assertEqual(asked.get("verdict"), cp.RUN)
            self.assertEqual(channel._approvals, {})

            restarted = make_config(control={"chat_id": GROUP, "topic_id": 307})
            restarted.source_path = config.source_path
            restarted.state.dir = tmp
            again = self.channel(restarted)
            again.bot = FakeBot(shared_pin=True)
            self.assertIn("approve_pending",
                          again._approval_cards[request().key].extra)
            run(again._approvals_tick(now=1015.0))
            self.assertIn("eeftychiou/swarmly#671", again._approvals)
            self.assertEqual(len(again._approvals), 1)

    def test_a_restart_leaves_an_unapproved_card_open(self):
        """A restart alone never approves a card or leaves a stale confirmation valid."""
        with TemporaryDirectory() as tmp:
            config = make_config(control={"chat_id": GROUP, "topic_id": 307})
            config.source_path = Path(tmp) / "config.yaml"
            config.state.dir = tmp
            channel = self.channel(config)
            run(channel._post_approval_card(request(), now=1000.0))

            restarted = make_config(control={"chat_id": GROUP, "topic_id": 307})
            restarted.source_path = config.source_path
            restarted.state.dir = tmp
            again = self.channel(restarted)
            again.bot = FakeBot(shared_pin=True)
            legacy = {}
            reply = run(again.handle_control_press(
                press("ctl:confirm:" + ac.confirm_code(request().key)),
                observed=legacy))
            self.assertEqual(legacy.get("verdict"), cp.REFUSED, reply)
            self.assertEqual(again._approvals, {})
            # Positive control: one tap opens the Undo window and records after it.
            asked = {}
            run(again.handle_control_press(press(ac.callback_data(request())),
                                           observed=asked))
            self.assertEqual(asked.get("verdict"), cp.RUN)
            self.assertEqual(again._approvals, {})
            run(again._approvals_tick(now=1015.0))
            self.assertIn("eeftychiou/swarmly#671", again._approvals)

    def test_a_card_is_still_actionable_after_a_restart(self):
        with TemporaryDirectory() as tmp:
            config = make_config(control={"chat_id": GROUP, "topic_id": 307})
            config.source_path = Path(tmp) / "config.yaml"
            config.state.dir = tmp
            channel = self.channel(config)
            run(channel._post_approval_card(request(), now=1000.0))

            restarted = make_config(control={"chat_id": GROUP, "topic_id": 307})
            restarted.source_path = config.source_path
            restarted.state.dir = tmp
            again = self.channel(restarted)
            again.bot = FakeBot(shared_pin=True)
            asked = {}
            run(again.handle_control_press(
                press(ac.callback_data(request()), at=1000.0 + 86400.0),
                observed=asked))
            self.assertEqual(asked.get("verdict"), cp.RUN)
            self.assertEqual(again._approvals, {})
            run(again._approvals_tick(now=1000.0 + 86400.0 + ac.UNDO_SECONDS + 1.0))
            self.assertIn("eeftychiou/swarmly#671", again._approvals)

    def test_a_moved_head_cancels_an_open_undo_window(self):
        channel = self.channel()
        old = run(channel._post_approval_card(request()))
        asked = {}
        run(channel.handle_control_press(press(ac.callback_data(request())),
                                         observed=asked))
        self.assertEqual(asked.get("verdict"), cp.RUN)
        self.assertIn("approve_pending", old.extra)
        run(channel._post_approval_card(request(head=NEW), now=1005.0))
        self.assertNotIn("approve_pending", old.extra)
        self.assertTrue(old.stale)
        run(channel._approvals_tick(now=1030.0))
        self.assertEqual(channel._approvals, {})
        observed = {}
        refused = run(channel.handle_control_press(
            press("ctl:confirm:" + ac.confirm_code(request().key)), observed=observed))
        self.assertEqual(observed.get("verdict"), cp.REFUSED, refused)
        self.assertEqual(channel._approvals, {})

    def test_a_legacy_confirm_code_approves_nothing(self):
        channel = self.channel()
        run(channel._post_approval_card(request()))
        observed = {}
        reply = run(channel.handle_control_press(
            press("ctl:confirm:" + ac.confirm_code(request().key)), observed=observed))
        self.assertEqual(observed.get("verdict"), cp.REFUSED, reply)
        self.assertEqual(channel._approvals, {})
        # Positive control: one tap opens the Undo window and records after it.
        asked = {}
        run(channel.handle_control_press(press(ac.callback_data(request())),
                                         observed=asked))
        self.assertEqual(asked.get("verdict"), cp.RUN)
        self.assertEqual(channel._approvals, {})
        run(channel._approvals_tick(now=1000.0 + ac.UNDO_SECONDS + 1.0))
        self.assertIn("eeftychiou/swarmly#671", channel._approvals)

    def test_a_newer_push_brings_back_a_dismissed_card(self):
        channel = self.channel()
        run(channel._post_approval_card(request(), report_at=1000.0))
        run(channel.handle_control_press(
            press("ctl:approval_dismiss:" + request().key)))
        self.assertIn("dismissed", channel._approval_refusal(request().key).lower())
        run(channel._post_approval_card(request(), report_at=2000.0))
        card = channel._approval_cards[request().key]
        self.assertFalse(card.dismissed)
        self.assertEqual(channel._approval_refusal(request().key), "")
        rows = buttons(channel.bot.edits[-1]["reply_markup"])
        callbacks = [b[1] for row in rows for b in row]
        self.assertIn("ctl:approval:" + request().key, callbacks)
        self.assertIn("ctl:approval_dismiss:" + request().key, callbacks)
        self.assertNotIn("approve_pending", card.extra)
        self.assertEqual(channel._approvals, {})
        asked = {}
        run(channel.handle_control_press(press(ac.callback_data(request())),
                                         observed=asked))
        self.assertEqual(asked.get("verdict"), cp.RUN)
        run(channel._approvals_tick(now=1000.0 + ac.UNDO_SECONDS + 1.0))
        self.assertIn("eeftychiou/swarmly#671", channel._approvals)

    def test_a_re_pushed_older_head_starts_a_fresh_window_nothing_carried(self):
        """A/B/A unstaling A drops any pending approval; A needs a fresh tap."""
        channel = self.channel()
        run(channel._post_approval_card(request(head=HEAD), report_at=1000.0))
        asked = {}
        run(channel.handle_control_press(press(ac.callback_data(request(head=HEAD))),
                                         observed=asked))
        self.assertEqual(asked.get("verdict"), cp.RUN)
        run(channel._post_approval_card(request(head=NEW), report_at=1500.0))
        run(channel._post_approval_card(request(head=HEAD), report_at=2000.0))
        card = channel._approval_cards[request(head=HEAD).key]
        self.assertFalse(card.stale)
        self.assertNotIn("approve_pending", card.extra)
        run(channel._approvals_tick(now=2000.0 + ac.UNDO_SECONDS + 1.0))
        self.assertEqual(channel._approvals, {})
        unarmed = {}
        reply = run(channel.handle_control_press(
            press("ctl:confirm:" + ac.confirm_code(card.key)), observed=unarmed))
        self.assertEqual(unarmed.get("verdict"), cp.REFUSED, reply)
        asked_again = {}
        run(channel.handle_control_press(press(ac.callback_data(request(head=HEAD))),
                                         observed=asked_again))
        self.assertEqual(asked_again.get("verdict"), cp.RUN)
        run(channel._approvals_tick(now=2000.0 + ac.UNDO_SECONDS + 1.0))
        self.assertIn("eeftychiou/swarmly#671", channel._approvals)

    def test_a_stale_head_drops_the_pending_undo_window(self):
        channel = self.channel()
        card = run(channel._post_approval_card(request()))
        asked = {}
        run(channel.handle_control_press(press(ac.callback_data(request())),
                                         observed=asked))
        self.assertEqual(asked.get("verdict"), cp.RUN)
        self.assertIn("approve_pending", card.extra)
        run(channel._post_approval_card(request(head=NEW)))
        self.assertNotIn("approve_pending", card.extra)
        self.assertFalse(channel._approval_timers)
        run(channel._approvals_tick(now=1000.0 + ac.UNDO_SECONDS + 1.0))
        self.assertEqual(channel._approvals, {})

    def test_dismiss_closes_the_card_without_approving(self):
        channel = self.channel()
        run(channel._post_approval_card(request()))
        dismissed = {}
        reply = run(channel.handle_control_press(
            press("ctl:approval_dismiss:" + request().key), observed=dismissed))
        self.assertEqual(dismissed.get("verdict"), cp.RUN, reply)
        self.assertIn("Dismissed", reply)
        self.assertIn("dismissed", channel._approval_refusal(request().key).lower())
        self.assertEqual(channel._approvals, {})
        self.assertIn("Dismissed", channel.bot.edits[-1]["text"])
        shown = [b[1] for b in flat(channel.bot.edits[-1]["reply_markup"])]
        self.assertFalse([data for data in shown if str(data or "").startswith("ctl:approval")])
        observed = {}
        run(channel.handle_control_press(press(ac.callback_data(request())),
                                         observed=observed))
        self.assertEqual(observed.get("verdict"), cp.REFUSED)
        self.assertEqual(channel._approvals, {})

    def test_a_dismissed_card_is_not_revived_by_a_replayed_report(self):
        channel = self.channel()
        run(channel._post_approval_card(request(), report_at=1000.0))
        run(channel.handle_control_press(
            press("ctl:approval_dismiss:" + request().key)))
        run(channel._post_approval_card(request(), report_at=1000.0))
        self.assertIn("dismissed",
                      channel._approval_refusal(request().key).lower())


class DriftReportTests(unittest.TestCase):
    def channel(self):
        channel = make_channel(make_config(control={"chat_id": GROUP, "topic_id": 307}))
        channel.bot = FakeBot(shared_pin=True)
        channel.control_round = lambda: None
        return channel

    def test_the_beat_turns_a_protected_push_report_into_one_card(self):
        with TemporaryDirectory() as tmp:
            channel = self.channel()
            channel.drift = dr.DriftLedger(Path(tmp) / "drift.json", clock=lambda: 1000.0)
            channel._approval_pr = lambda repo, head: {
                "number": PR, "title": "667: a pending QA pass is not a QA pass",
                "author": "DeepSeek", "branch": "deepseek/671-gate", "head": ""}
            channel._gh_client = SimpleNamespace(pr_view=lambda repo, number: {
                "number": PR, "state": "OPEN", "headRefOid": HEAD,
                "files": [{"path": "swarmly/telegram/roles/qa-tester.md"}],
                "mergeable": "MERGEABLE"})
            dr.append_inbox(
                str(channel.drift.path), "protected_path_unapproved", "push refused",
                data={"repo": "eeftychiou/swarmly", "branch": "main", "head": HEAD,
                      "files": ["swarmly/telegram/roles/qa-tester.md"],
                      "subject": "667: a pending QA pass is not a QA pass",
                      "asked_by": "DeepSeek"})
            self.assertEqual(run(channel._approvals_tick(now=1000.0)), 1)
            self.assertEqual(run(channel._approvals_tick(now=1001.0)), 1)
            self.assertEqual(len(channel.bot.sent), 1)      # one card, however often the beat
            text = channel.bot.sent[0]["text"]
            self.assertIn("eeftychiou/swarmly#671", text)
            self.assertIn("<code>95de3e0</code>", text)
            self.assertIn("asked by DeepSeek", text)

    def test_a_replayed_report_does_not_revive_a_superseded_card(self):
        with TemporaryDirectory() as tmp:
            channel = self.channel()
            channel.drift = dr.DriftLedger(Path(tmp) / "drift.json", clock=lambda: 1000.0)
            channel._approval_pr = lambda repo, head: {
                "number": PR, "title": "a protected change", "author": "DeepSeek",
                "branch": "deepseek/671-gate", "head": ""}
            heads = iter((HEAD, NEW))
            channel._gh_client = SimpleNamespace(pr_view=lambda repo, number: {
                "number": PR, "state": "OPEN", "headRefOid": next(heads),
                "files": [{"path": "swarmly/telegram/roles/qa-tester.md"}],
                "mergeable": "MERGEABLE"})
            rows = [
                channel.drift.make("protected_path_unapproved", "push A", at=900.0,
                                   data={"repo": "eeftychiou/swarmly", "branch": "b",
                                         "head": HEAD,
                                         "files": ["swarmly/telegram/roles/qa-tester.md"]}),
                channel.drift.make("protected_path_unapproved", "push B", at=950.0,
                                   data={"repo": "eeftychiou/swarmly", "branch": "b",
                                         "head": NEW,
                                         "files": ["swarmly/telegram/roles/qa-tester.md"]}),
            ]
            channel.drift.rows.extend(rows)
            channel.drift._save()
            run(channel._approvals_tick(now=1000.0))
            old = channel._approval_cards[request().key]
            self.assertTrue(old.stale)
            for moment in (1001.0, 1002.0, 1003.0):     # the beat replays both rows each time
                run(channel._approvals_tick(now=moment))
            self.assertTrue(old.stale)                  # replaying A is not a new push of A
            self.assertNotEqual(channel._approval_refusal(old.key), "")
            observed = {}
            run(channel.handle_control_press(press(ac.callback_data(request())),
                                             observed=observed))
            self.assertEqual(observed.get("verdict"), cp.REFUSED)


class ProactiveCardTests(unittest.TestCase):
    """#774: a protected-path PR gets its card when opened/linked, not only after a refusal."""

    def channel(self, tmp):
        config = make_config(control={"chat_id": GROUP, "topic_id": 307},
                             github={"login": "bot", "poll_minutes": 5})
        config.source_path = Path(tmp) / "config.yaml"
        config.state.dir = tmp
        channel = make_channel(config)
        channel.bot = FakeBot(shared_pin=True)
        channel.control_round = lambda: None
        channel.is_coordinator = lambda *args, **kwargs: True
        return channel

    @staticmethod
    def view(head=HEAD, files=("docs/ROLES.md",), state="OPEN", title="docs"):
        return {"number": PR, "title": title, "author": {"login": "DeepSeek"},
                "state": state, "headRefOid": head, "headRefName": "deepseek/671-gate",
                "files": [{"path": path} for path in files],
                "mergeable": "MERGEABLE",
                "url": f"https://github.com/eeftychiou/swarmly/pull/{PR}"}

    def test_an_open_protected_pr_gets_one_card_without_a_refused_merge(self):
        from swarmly.github.watch import GitHubPollOutcome, GitHubWatcher
        with TemporaryDirectory() as tmp:
            channel = self.channel(tmp)
            client = mock.MagicMock()
            row = {"number": PR, "headRefOid": HEAD, "body": "Closes #757",
                   "title": "docs: hand-over wording", "author": {"login": "DeepSeek"},
                   "headRefName": "deepseek/671-gate", "mergeable": "MERGEABLE",
                   "url": f"https://github.com/eeftychiou/swarmly/pull/{PR}",
                   "files": [{"path": "docs/ROLES.md"}]}
            client.open_prs.return_value = [row]
            client.pr_diff.return_value = ""
            watcher = GitHubWatcher(channel.config, client=client,
                                    state_path=Path(tmp) / "gh.json", channel=channel)
            project = SimpleNamespace(repo="eeftychiou/swarmly", key="webapp")
            run(watcher._check_new_prs(project, None, GitHubPollOutcome()))
            self.assertEqual(channel.drift.rows, [])
            self.assertEqual(len(channel.bot.sent), 1)
            text = channel.bot.sent[0]["text"]
            self.assertIn("eeftychiou/swarmly#671", text)
            self.assertIn("<code>95de3e0</code>", text)
            self.assertIn("docs/ROLES.md", text)
            self.assertEqual(channel.bot.sent[0]["chat_id"], GROUP)
            self.assertEqual(channel.bot.sent[0]["message_thread_id"], 307)
            card = channel._approval_cards[request(head=HEAD).key]
            self.assertEqual((card.request.head, card.request.number, card.request.files),
                             (HEAD, PR, ("docs/ROLES.md",)))
            self.assertFalse(card.stale)
            buttons_text = [b[0] for b in flat(channel.bot.sent[0]["reply_markup"])]
            self.assertIn("✅ Approve", buttons_text)
            # the next poll of the same open head edits nothing and posts no second card,
            # even after the clock moves past the view cache (#777 review)
            channel._test_clock["t"] += 300
            run(watcher._check_new_prs(project, None, GitHubPollOutcome()))
            self.assertEqual(len(channel.bot.sent), 1)
            self.assertEqual(channel.bot.edits, [])
            # a mention of the same head also leaves the live card untouched
            channel._test_clock["t"] += 300
            channel._gh_client = SimpleNamespace(pr_view=lambda repo, number: row)

            async def mention():
                await channel.send(
                    f"Still open: https://github.com/eeftychiou/swarmly/pull/{PR}",
                    chat_id=GROUP, thread_id=309)
                pending = [t for t in list(channel._self_tasks) if not t.done()]
                if pending:
                    await asyncio.gather(*pending)

            run(mention())
            self.assertEqual(len(channel.bot.sent), 1)
            self.assertEqual(channel.bot.edits, [])

    def test_a_named_protected_pr_posts_its_card_and_a_new_head_supersedes_it(self):
        with TemporaryDirectory() as tmp:
            channel = self.channel(tmp)
            current = {"pr": self.view(head=HEAD, title="docs: hand-over wording")}
            channel._gh_client = SimpleNamespace(
                pr_view=lambda repo, number: current["pr"])

            async def announce():
                await channel.send(
                    f"Opened https://github.com/eeftychiou/swarmly/pull/{PR}",
                    chat_id=GROUP, thread_id=309)
                pending = [t for t in list(channel._self_tasks) if not t.done()]
                if pending:
                    await asyncio.gather(*pending)

            run(announce())
            self.assertEqual(len(channel.bot.sent), 1)
            self.assertEqual(channel.bot.sent[0]["message_thread_id"], 309)
            old = channel._approval_cards[request(head=HEAD).key]
            self.assertFalse(old.stale)
            current["pr"] = self.view(head=NEW, title="docs: hand-over wording")
            channel._test_clock["t"] += 60
            run(announce())
            self.assertEqual(len(channel.bot.sent), 2)
            fresh = channel._approval_cards[request(head=NEW).key]
            self.assertTrue(old.stale)
            self.assertFalse(fresh.stale)
            self.assertEqual(fresh.request.head, NEW)
            self.assertIn("Superseded", channel.bot.edits[-1]["text"])

    def test_a_link_command_for_a_protected_pr_posts_its_card(self):
        with TemporaryDirectory() as tmp:
            channel = self.channel(tmp)
            channel.is_coordinator = lambda *args, **kwargs: True
            channel._gh_client = SimpleNamespace(
                pr_view=lambda repo, number: self.view(title="docs: hand-over wording"))
            url = f"https://github.com/eeftychiou/swarmly/pull/{PR}"

            async def go():
                await channel.handle_event(event(
                    f"/link {url} as work", author_id=ADMIN_ID, username="admin",
                    is_bot=False, thread_id=307, message_id=9))
                pending = [t for t in list(channel._self_tasks) if not t.done()]
                if pending:
                    await asyncio.gather(*pending)

            run(go())
            self.assertEqual(channel.drift.rows, [])
            self.assertEqual(len(channel.bot.sent), 1)
            self.assertIn("eeftychiou/swarmly#671", channel.bot.sent[0]["text"])
            self.assertIn("<code>95de3e0</code>", channel.bot.sent[0]["text"])
            self.assertEqual(channel.bot.sent[0]["message_thread_id"], 307)

    def test_a_topic_command_for_a_protected_pr_posts_its_card(self):
        with TemporaryDirectory() as tmp:
            channel = self.channel(tmp)
            channel._gh_client = SimpleNamespace(
                pr_view=lambda repo, number: self.view(title="docs: hand-over wording"))
            url = f"https://github.com/eeftychiou/swarmly/pull/{PR}"

            async def go():
                await channel.handle_event(event(
                    f"/topic {url}", author_id=ADMIN_ID, username="admin",
                    is_bot=False, thread_id=307, message_id=9))
                pending = [t for t in list(channel._self_tasks) if not t.done()]
                if pending:
                    await asyncio.gather(*pending)

            run(go())
            self.assertEqual(len(channel.bot.sent), 1)
            self.assertIn("eeftychiou/swarmly#671", channel.bot.sent[0]["text"])
            self.assertEqual(channel.bot.sent[0]["message_thread_id"], 307)

    def test_link_and_topic_do_not_register_ci_watches(self):
        with TemporaryDirectory() as tmp:
            channel = self.channel(tmp)
            channel._gh_client = SimpleNamespace(
                pr_view=lambda repo, number: self.view(title="docs: hand-over wording"))
            url = f"https://github.com/eeftychiou/swarmly/pull/{PR}"

            async def go():
                for text in (f"/link {url} as work", f"/topic {url}"):
                    await channel.handle_event(event(
                        text, author_id=ADMIN_ID, username="admin",
                        is_bot=False, thread_id=307, message_id=9))
                    pending = [t for t in list(channel._self_tasks) if not t.done()]
                    if pending:
                        await asyncio.gather(*pending)

            with mock.patch("swarmly.github.watch.register_ci_watch") as watch:
                run(go())
            self.assertFalse(watch.called)
            self.assertEqual(len(channel.bot.sent), 1)

    def test_a_non_coordinator_mention_posts_no_card_and_reads_no_pr(self):
        with TemporaryDirectory() as tmp:
            channel = self.channel(tmp)
            channel.is_coordinator = lambda *args, **kwargs: False
            reads = []
            channel._gh_client = SimpleNamespace(
                pr_view=lambda repo, number: reads.append((repo, number)) or self.view())

            async def announce():
                await channel.send(
                    f"Opened https://github.com/eeftychiou/swarmly/pull/{PR}",
                    chat_id=GROUP, thread_id=309)
                pending = [t for t in list(channel._self_tasks) if not t.done()]
                if pending:
                    await asyncio.gather(*pending)

            run(announce())
            self.assertEqual(channel.bot.sent, [])
            self.assertEqual(reads, [])

    def test_repeated_mentions_use_the_short_pr_view_cache(self):
        with TemporaryDirectory() as tmp:
            channel = self.channel(tmp)
            reads = []

            def view(repo, number):
                reads.append((repo, number))
                return self.view(title="docs: hand-over wording")

            channel._gh_client = SimpleNamespace(pr_view=view)

            async def announce():
                await channel.send(
                    f"Opened https://github.com/eeftychiou/swarmly/pull/{PR}",
                    chat_id=GROUP, thread_id=309)
                pending = [t for t in list(channel._self_tasks) if not t.done()]
                if pending:
                    await asyncio.gather(*pending)

            run(announce())
            channel._test_clock["t"] += 5
            run(announce())
            self.assertEqual(len(reads), 1)
            self.assertEqual(len(channel.bot.sent), 1)
            self.assertEqual(channel.bot.edits, [])
            channel._test_clock["t"] += 60
            run(announce())
            self.assertEqual(len(reads), 2)
            self.assertEqual(channel.bot.edits, [])

    @staticmethod
    def _view_998():
        return ProactiveCardTests.view(
            head="69959a3a6e347b8cf426fe65e7de0fd18e784d2b",
            title="Require design compliance and edge-case checks in reviewer prompts",
            files=("docs/telegram/PROTOCOL.md",
                   "swarmly/telegram/guide/user-guide.md",
                   "swarmly/telegram/roles/qa-tester.md",
                   "swarmly/telegram/roles/reviewer.md",
                   "swarmly/telegram/roles/security-reviewer.md",
                   "tests/test_roles.py"))

    def test_a_coordinator_link_line_for_pr_998_posts_one_card_and_lists_it(self):
        """#1001: the coordinator links #998 as owner/repo#N, not only a /pull/ URL."""
        with TemporaryDirectory() as tmp:
            channel = self.channel(tmp)
            channel._admin_inbox_thread_id = 999
            view = self._view_998()
            channel._gh_client = SimpleNamespace(pr_view=lambda repo, number: view)
            text = ("LINK: eeftychiou/swarmly#998 as work — Require design compliance "
                    "and edge-case checks in reviewer prompts")

            async def announce():
                await channel.send(text, chat_id=GROUP, thread_id=309)
                pending = [t for t in list(channel._self_tasks) if not t.done()]
                if pending:
                    await asyncio.gather(*pending)

            with mock.patch("swarmly.github.watch.register_ci_watch") as watch:
                run(announce())
            cards = [sent for sent in channel.bot.sent
                     if sent.get("text", "").startswith(("⚙️ 🔑 Approval needed", "🔐 Approval needed"))]
            self.assertEqual(len(cards), 1, channel.bot.sent)
            self.assertEqual(cards[0]["chat_id"], GROUP)
            # #1006: the full card stays in the PR's own topic (309); the Admin inbox
            # (999) gets one short link to it instead of the card.
            self.assertEqual(cards[0]["message_thread_id"], 309)
            self.assertIn("eeftychiou/swarmly#998", cards[0]["text"])
            self.assertIn("<code>69959a3</code>", cards[0]["text"])
            self.assertIn("swarmly/telegram/roles/reviewer.md", cards[0]["text"])
            inbox_links_sent = [sent for sent in channel.bot.sent
                                if sent.get("message_thread_id") == 999]
            self.assertEqual(len(inbox_links_sent), 1, channel.bot.sent)
            self.assertIn("approve protected-path push", inbox_links_sent[0]["text"])
            self.assertIn("eeftychiou/swarmly #998", inbox_links_sent[0]["text"])
            self.assertIn("/309/", inbox_links_sent[0]["text"])
            self.assertNotIn("reply_markup", inbox_links_sent[0])
            self.assertFalse(any("posted in Admin inbox" in sent.get("text", "")
                                 for sent in channel.bot.sent))
            self.assertEqual(watch.call_count, 1)

            # A later turn naming the same PR does not repeat the card, and the poll
            # hook for the same open head finds the existing card.
            with mock.patch("swarmly.github.watch.register_ci_watch"):
                run(announce())
            run(channel._approval_check_pr("eeftychiou/swarmly", 998, view=view))
            self.assertEqual(
                len([sent for sent in channel.bot.sent
                     if sent.get("text", "").startswith(("⚙️ 🔑 Approval needed", "🔐 Approval needed"))]), 1)
            reply = run(channel._handle_approve(event(
                "/approve list", author_id=ADMIN_ID, username="admin", is_bot=False,
                message_id=12)))
            self.assertIn("Cards waiting (1):", reply)
            self.assertIn("eeftychiou/swarmly#998 head 69959a3", reply)
            self.assertIn("live card", reply)

    def test_pr_refs_reads_an_owner_repo_hash_reference(self):
        from swarmly.telegram.channel import pr_refs
        text = ("LINK: eeftychiou/swarmly#998 as work — Require design compliance "
                "and edge-case checks in reviewer prompts")
        self.assertEqual(pr_refs(text, default_repo="eeftychiou/swarmly"),
                         [("eeftychiou/swarmly", 998)])

    def test_a_non_protected_or_already_approved_pr_gets_no_proactive_card(self):
        from swarmly.github.client import PR as PRView
        with TemporaryDirectory() as tmp:
            channel = self.channel(tmp)
            channel._gh_client = SimpleNamespace(pr_view=lambda repo, number: PRView(
                number=PR, title="code", body="", author="DeepSeek", state="OPEN",
                head_ref="deepseek/671-gate", head=HEAD,
                files=("swarmly/telegram/owed.py",)))
            run(channel._approval_check_pr("eeftychiou/swarmly", PR))
            self.assertEqual(channel.bot.sent, [])
            channel._gh_client = SimpleNamespace(pr_view=lambda repo, number: PRView(
                number=PR, title="docs", body="", author="DeepSeek", state="OPEN",
                head_ref="deepseek/671-gate", head=HEAD,
                files=("docs/ROLES.md",)))
            channel._approvals = {
                f"eeftychiou/swarmly#{PR}": {"repo": "eeftychiou/swarmly", "number": PR,
                                             "head": HEAD, "approved_by": ADMIN_ID}}
            run(channel._approval_check_pr("eeftychiou/swarmly", PR))
            self.assertEqual(channel.bot.sent, [])
            channel._approvals = {}
            channel._gh_client = SimpleNamespace(pr_view=lambda repo, number: PRView(
                number=PR, title="docs", body="", author="DeepSeek", state="MERGED",
                head_ref="deepseek/671-gate", head=HEAD,
                files=("docs/ROLES.md",)))
            run(channel._approval_check_pr("eeftychiou/swarmly", PR))
            self.assertEqual(channel.bot.sent, [])

    def test_agents_md_gets_a_card_and_the_gate_refuses_it_until_approve(self):
        """#932: the tracked lowercase agents.md gets its card and is gated until /approve."""
        from swarmly.github.client import PR as PRView
        with TemporaryDirectory() as tmp:
            channel = self.channel(tmp)
            view = PRView(
                number=PR, title="project instructions", body="", author="DeepSeek",
                state="OPEN", head_ref="deepseek/932-agents-md", head=HEAD,
                files=("agents.md",), mergeable="MERGEABLE")
            channel._gh_client = SimpleNamespace(pr_view=lambda repo, number: view)
            run(channel._approval_check_pr("eeftychiou/swarmly", PR, place=(GROUP, 307)))
            self.assertEqual(len(channel.bot.sent), 1)
            text = channel.bot.sent[0]["text"]
            self.assertIn("eeftychiou/swarmly#671", text)
            self.assertIn("<code>95de3e0</code>", text)
            self.assertIn("agents.md", text)
            card = channel._approval_cards[request(head=HEAD, files=("agents.md",)).key]
            self.assertEqual(card.request.files, ("agents.md",))
            self.assertFalse(card.stale)
            buttons_text = [b[0] for b in flat(channel.bot.sent[0]["reply_markup"])]
            self.assertIn("✅ Approve", buttons_text)

            gate_view = {
                "headRefOid": HEAD, "number": PR,
                "url": f"https://github.com/eeftychiou/swarmly/pull/{PR}",
                "files": [{"path": "agents.md"}],
                "statusCheckRollup": [{"name": "ci", "status": "COMPLETED",
                                       "conclusion": "SUCCESS"}],
                "comments": [
                    {"body": f"Head {HEAD[:7]}: Verdict: merge.\n— Antigravity"},
                    {"body": f"QA: pass at {HEAD[:7]}.\n— Claudebot"},
                ],
                "commits": [{"authors": [{"name": "Codex"}]}],
            }
            self.assertEqual(
                mg.evaluate(gate_view, approvals=channel._approvals),
                [
                    f"admin approval for {HEAD[:7]}: an approval card is waiting above "
                    "(PR changes protected files: agents.md)"
                ],
            )

            run(channel.handle_event(event(
                f"/approve eeftychiou/swarmly#{PR} {HEAD[:7]}",
                author_id=ADMIN_ID, username="admin", is_bot=False,
                thread_id=307, message_id=10,
            )))
            self.assertIn(f"Approved eeftychiou/swarmly#{PR}",
                          channel._test_sender.sent[-1]["text"])
            self.assertTrue(gov.has_approval(
                channel._approvals, HEAD, pr_repo="eeftychiou/swarmly", pr_number=PR))
            self.assertEqual(mg.evaluate(gate_view, approvals=channel._approvals), [])

    def test_a_dismissed_head_is_not_revived_by_a_proactive_check(self):
        with TemporaryDirectory() as tmp:
            channel = self.channel(tmp)
            channel._gh_client = SimpleNamespace(
                pr_view=lambda repo, number: self.view())
            run(channel._approval_check_pr("eeftychiou/swarmly", PR))
            self.assertEqual(len(channel.bot.sent), 1)
            run(channel.handle_control_press(press("ctl:approval_dismiss:" + request().key)))
            channel._test_clock["t"] += 5
            run(channel._approval_check_pr("eeftychiou/swarmly", PR))
            self.assertEqual(len(channel.bot.sent), 1)
            self.assertTrue(channel._approval_cards[request().key].dismissed)


class ApproveListStateTests(unittest.TestCase):
    """#920: /approve list hides merged/closed PRs, prunes their cards, and fails open."""

    def channel(self, tmp=None):
        config = make_config(control={"chat_id": GROUP, "topic_id": 307})
        if tmp:
            config.source_path = Path(tmp) / "config.yaml"
            config.state.dir = tmp
        channel = make_channel(config)
        channel.bot = FakeBot(shared_pin=True)
        channel.control_round = lambda: None
        channel.is_coordinator = lambda now=None: True
        return channel

    @staticmethod
    def approval(number, head, *, repo="eeftychiou/swarmly"):
        return {"repo": repo, "number": number, "head": head,
                "approved_at": "2026-12-20T10:00:00Z"}

    def listing(self, channel):
        return run(channel._handle_approve(event(
            "/approve list", author_id=ADMIN_ID, username="admin", is_bot=False,
            message_id=30)))

    def test_merged_and_closed_prs_are_hidden_and_counted(self):
        channel = self.channel()
        channel._approvals = {
            "eeftychiou/swarmly#1": self.approval(1, "1" * 40),
            "eeftychiou/swarmly#2": self.approval(2, "2" * 40),
            "eeftychiou/swarmly#3": self.approval(3, "3" * 40),
        }
        states = {1: "merged", 2: "closed", 3: "open"}
        channel.approval_state_reader = lambda _repo, number: states[number]
        reply = self.listing(channel)
        self.assertIn("Admin approvals (1):", reply)
        self.assertIn("eeftychiou/swarmly#3", reply)
        self.assertIn("3333333", reply)
        self.assertNotIn("eeftychiou/swarmly#1", reply)
        self.assertNotIn("eeftychiou/swarmly#2", reply)
        self.assertIn("2 entries for merged/closed PRs hidden", reply)

    def test_merged_and_closed_cards_are_pruned_from_memory_and_file(self):
        with TemporaryDirectory() as tmp:
            channel = self.channel(tmp)
            merged = request(number=101, head=HEAD)
            closed = request(number=102, head=NEW)
            opened = request(number=103, head="b" * 40)
            for card_request in (merged, closed, opened):
                run(channel._post_approval_card(card_request, now=1000.0))
            cards_path = channel._approval_cards_path()
            self.assertEqual(len(channel._approval_cards), 3)
            self.assertEqual(len(json.loads(cards_path.read_text(encoding="utf-8"))["cards"]), 3)

            states = {101: "merged", 102: "closed", 103: "open"}
            channel.approval_state_reader = lambda _repo, number: states[number]
            channel._approvals = {"eeftychiou/swarmly#101": self.approval(101, HEAD)}
            reply = self.listing(channel)

            self.assertNotIn(merged.key, channel._approval_cards)
            self.assertNotIn(closed.key, channel._approval_cards)
            self.assertIn(opened.key, channel._approval_cards)
            saved = json.loads(cards_path.read_text(encoding="utf-8"))["cards"]
            self.assertEqual([row["request"]["head"] for row in saved], [opened.head])
            self.assertIn("eeftychiou/swarmly#103", reply)
            self.assertNotIn("eeftychiou/swarmly#101", reply)
            self.assertIn("3 entries for merged/closed PRs hidden", reply)

    def test_unknown_state_keeps_the_entry_and_marks_it(self):
        with TemporaryDirectory() as tmp:
            channel = self.channel(tmp)
            card_request = request(number=201, head=HEAD)
            run(channel._post_approval_card(card_request, now=1000.0))
            channel._approvals = {"eeftychiou/swarmly#201": self.approval(201, HEAD)}
            channel.approval_state_reader = lambda _repo, _number: None
            reply = self.listing(channel)
            self.assertIn("eeftychiou/swarmly#201", reply)
            self.assertIn("(state unknown)", reply)
            self.assertGreaterEqual(reply.count("(state unknown)"), 2)
            self.assertNotIn("hidden", reply)
            self.assertIn(card_request.key, channel._approval_cards)

    def test_hiding_a_merged_approval_keeps_the_open_prs_approval_unchanged(self):
        channel = self.channel()
        open_head, merged_head = "c" * 40, "d" * 40
        channel._approvals = {
            "eeftychiou/swarmly#301": self.approval(301, merged_head),
            "eeftychiou/swarmly#302": self.approval(302, open_head),
        }
        states = {301: "merged", 302: "open"}
        channel.approval_state_reader = lambda _repo, number: states[number]
        reply = self.listing(channel)
        self.assertIn("eeftychiou/swarmly#302", reply)
        self.assertNotIn("eeftychiou/swarmly#301", reply)
        self.assertTrue(gov.has_approval(channel._approvals, open_head,
                                         pr_repo="eeftychiou/swarmly", pr_number=302))
        self.assertTrue(gov.has_approval(channel._approvals, merged_head,
                                         pr_repo="eeftychiou/swarmly", pr_number=301))
        self.assertFalse(gov.has_approval(channel._approvals, "e" * 40,
                                          pr_repo="eeftychiou/swarmly", pr_number=302))

    def test_the_beat_prunes_a_merged_card_and_skips_its_report(self):
        with TemporaryDirectory() as tmp:
            channel = self.channel(tmp)
            channel.drift = dr.DriftLedger(Path(tmp) / "drift.json", clock=lambda: 1000.0)
            merged = request(number=401, head=HEAD)
            run(channel._post_approval_card(merged, now=1000.0))
            cards_path = channel._approval_cards_path()
            channel._approval_pr = lambda repo, head: {
                "number": 401, "title": "a protected change", "author": "DeepSeek",
                "branch": "deepseek/671-gate", "head": ""}
            dr.append_inbox(
                str(channel.drift.path), "protected_path_unapproved", "push refused",
                data={"repo": "eeftychiou/swarmly", "branch": "main", "head": HEAD,
                      "files": ["AGENTS.md"], "asked_by": "DeepSeek"})
            channel.approval_state_reader = lambda _repo, _number: "merged"
            posted = run(channel._approvals_tick(now=1001.0))
            self.assertEqual(posted, 0)
            self.assertNotIn(merged.key, channel._approval_cards)
            saved = json.loads(cards_path.read_text(encoding="utf-8"))["cards"]
            self.assertEqual(saved, [])


class MergeReportTests(unittest.TestCase):
    def channel(self):
        channel = make_channel(make_config(control={"chat_id": GROUP, "topic_id": 307}))
        channel.bot = FakeBot(shared_pin=True)
        channel.control_round = lambda: None
        return channel

    def test_a_refused_merge_reports_the_pr_head_and_the_tick_posts_a_card(self):
        view = {
            "headRefOid": HEAD, "baseRefOid": "b" * 40, "number": 547,
            "url": "https://github.com/eeftychiou/swarmly/pull/547",
            "title": "a protected change", "author": {"login": "eeftychiou"},
            "headRefName": "deepseek/674-approval-card",
            "files": [{"path": "AGENTS.md"}], "comments": [],
            "statusCheckRollup": [{"name": "lint", "status": "COMPLETED",
                                   "conclusion": "SUCCESS"}],
            "commits": [{"authors": [{"name": "DeepSeek"}]}],
        }
        with TemporaryDirectory() as tmp:
            env = {"SWARMLY_ALIAS": "DeepSeek",
                   "SWARMLY_PROTECTED_PATHS": json.dumps(["AGENTS.md"]),
                   "SWARMLY_APPROVALS_FILE": str(Path(tmp) / "missing.json")}
            report = {}
            why = mg.check("gh", ["pr", "merge", "547"], env, view=view, report=report)
            self.assertIsNotNone(why)
            self.assertIn("an approval card is waiting above", why)
            self.assertEqual(report["repo"], "eeftychiou/swarmly")
            self.assertEqual(report["number"], 547)
            self.assertEqual(report["head"], HEAD)
            self.assertEqual(report["files"], ["AGENTS.md"])

            channel = self.channel()
            channel.drift = dr.DriftLedger(Path(tmp) / "drift.json", clock=lambda: 1000.0)
            channel._gh_client = SimpleNamespace(pr_view=lambda repo, number: {
                "number": 547, "state": "OPEN", "headRefOid": HEAD,
                "files": [{"path": "AGENTS.md"}], "mergeable": "MERGEABLE"})
            row = channel.drift.make("merge_gate_refused", "gh pr merge 547", at=950.0,
                                     data=report)
            channel.drift.rows.append(row)
            channel.drift._save()
            run(channel._approvals_tick(now=1000.0))
            self.assertEqual(len(channel.bot.sent), 1)
            card = channel._approval_cards[request(head=HEAD, number=547).key]
            self.assertEqual(card.request.head, HEAD)
            self.assertEqual(card.request.number, 547)
            self.assertIn("eeftychiou/swarmly#547", channel.bot.sent[0]["text"])

    def test_the_merge_refusal_keeps_the_approve_fallback(self):
        """The refusal is the only text a bot sees if the card cannot be delivered."""
        view = {
            "headRefOid": HEAD, "number": 547,
            "url": "https://github.com/eeftychiou/swarmly/pull/547",
            "files": [{"path": "AGENTS.md"}], "comments": [],
            "statusCheckRollup": [{"name": "lint", "status": "COMPLETED",
                                   "conclusion": "SUCCESS"}],
        }
        with TemporaryDirectory() as tmp:
            env = {"SWARMLY_ALIAS": "DeepSeek",
                   "SWARMLY_PROTECTED_PATHS": json.dumps(["AGENTS.md"]),
                   "SWARMLY_APPROVALS_FILE": str(Path(tmp) / "missing.json")}
            why = mg.check("gh", ["pr", "merge", "547"], env, view=view)
        self.assertIn("an approval card is waiting above", why)
        self.assertIn("/approve", why)

    def test_guard_main_writes_the_report_and_the_tick_posts_one_card(self):
        """End to end: guard.main -> drift inbox -> tick -> one card bound to the PR head."""
        with TemporaryDirectory() as tmp:
            real_gh = Path(tmp) / "gh"
            real_gh.write_text("", encoding="utf-8")
            ledger = Path(tmp) / "drift.json"
            fake = types.ModuleType("merge_gate")

            def fake_check(real, args, env, *, view=None, cwd=None, report=None,
                           outcome=None):
                if report is not None:
                    report.update({"repo": "eeftychiou/swarmly", "number": 547,
                                   "head": HEAD, "files": ["AGENTS.md"],
                                   "branch": "deepseek/674-approval-card",
                                   "title": "a protected change", "author": "eeftychiou"})
                return ("the merge gate is not met on head 95de3e0: missing admin approval "
                        "for 95de3e0: an approval card is waiting above (PR changes "
                        "protected files: AGENTS.md).")

            fake.check = fake_check
            fake.bypassed = lambda args, env: False
            environ = {"SWARMLY_ALIAS": "DeepSeek", "SWARMLY_REAL_GH": str(real_gh),
                       "SWARMLY_DRIFT_FILE": str(ledger)}
            with mock.patch.dict(sys.modules, {"merge_gate": fake}), \
                    mock.patch.dict(os.environ, environ):
                code = guard.main(["gh", "pr", "merge", "547"])
            self.assertEqual(code, guard.REFUSED)
            self.assertTrue(Path(str(ledger.with_suffix(".inbox.jsonl"))).is_file())

            channel = self.channel()
            channel.drift = dr.DriftLedger(ledger, clock=lambda: 1000.0)
            channel._gh_client = SimpleNamespace(pr_view=lambda repo, number: {
                "number": 547, "state": "OPEN", "headRefOid": HEAD,
                "files": [{"path": "AGENTS.md"}], "mergeable": "MERGEABLE"})
            run(channel._approvals_tick(now=1000.0))
            self.assertEqual(len(channel.bot.sent), 1)
            card = channel._approval_cards[request(head=HEAD, number=547).key]
            self.assertEqual(card.request.head, HEAD)
            self.assertEqual(card.request.number, 547)
            self.assertTrue(card.request.asked_by)
            self.assertIn("eeftychiou/swarmly#547", channel.bot.sent[0]["text"])

    def test_non_coordinator_own_card_approve_and_dismiss_succeed(self):
        channel = self.channel()
        channel.current_coordinator = lambda: "Claudebot"
        req = request()
        run(channel._post_approval_card(req))
        asked = {}
        first = run(channel.handle_control_press(press(ac.callback_data(req)), observed=asked))
        self.assertEqual(asked.get("verdict"), cp.RUN, first)
        self.assertIn("Approved", first)
        run(channel._approvals_tick(now=1000.0 + ac.UNDO_SECONDS + 1.0))
        self.assertIn("eeftychiou/swarmly#671", channel._approvals)

        req2 = request(head=NEW, number=PR + 1)
        run(channel._post_approval_card(req2))
        dismissed = {}
        d_reply = run(channel.handle_control_press(
            press(ac.dismiss_callback_data(req2)), observed=dismissed))
        self.assertEqual(dismissed.get("verdict"), cp.RUN, d_reply)
        self.assertIn("Dismissed", d_reply)

    def test_non_coordinator_stale_card_gives_card_refusal_before_lease(self):
        channel = self.channel()
        channel.current_coordinator = lambda: "Claudebot"
        req = request()
        run(channel._post_approval_card(req))
        channel._approval_cards[req.key].stale = True
        channel._approval_cards[req.key].extra["moved_to"] = NEW
        asked = {}
        reply = run(channel.handle_control_press(press(ac.callback_data(req)), observed=asked))
        self.assertEqual(asked.get("verdict"), cp.REFUSED)
        self.assertIn("head moved", reply)
        self.assertNotIn("coordinates now", reply)

    def test_refused_control_press_logs_info_with_actor_action_target_reason(self):
        channel = self.channel()
        channel.current_coordinator = lambda: "Claudebot"
        with self.assertLogs("swarmly.telegram", level="INFO") as logs:
            run(channel.handle_control_press(press("ctl:bot.pause")))
        self.assertTrue(any(
            "refused" in line.lower() and str(ADMIN_ID) in line and "bot.pause" in line
            for line in logs.output), logs.output)

    def test_quarantined_bot_refuses_own_approval_card_press(self):
        channel = self.channel()
        req = request()
        run(channel._post_approval_card(req))
        channel._frozen = True
        channel._freeze_ref = "honeytoken"
        asked = {}
        reply = run(channel.handle_control_press(press(ac.callback_data(req)), observed=asked))
        self.assertEqual(asked.get("verdict"), cp.REFUSED, reply)
        self.assertIn("quarantine", reply.lower())

    def test_quarantined_bot_refuses_any_control_press(self):
        channel = self.channel()
        channel._frozen = True
        channel._freeze_ref = "honeytoken"
        for data in ("ctl:bot.pause", "ctl:swarm.sync"):
            asked = {}
            reply = run(channel.handle_control_press(press(data), observed=asked))
            self.assertEqual(asked.get("verdict"), cp.REFUSED, reply)
            self.assertIn("quarantine", reply.lower())

    def test_paused_or_quota_frozen_bot_refuses_approval_card_press(self):
        for ref in ("pause", "quota"):
            with self.subTest(ref=ref):
                channel = self.channel()
                req = request()
                run(channel._post_approval_card(req))
                channel._frozen = True
                channel._freeze_ref = ref
                asked = {}
                reply = run(channel.handle_control_press(
                    press(ac.callback_data(req)), observed=asked))
                self.assertEqual(asked.get("verdict"), cp.REFUSED, reply)
                self.assertIn("frozen", reply.lower())

    def test_frozen_or_quarantined_bot_refuses_topic_card_press_and_logs_info(self):
        from swarmly.telegram import topic_cards as tc
        channel = self.channel()
        card = tc.Card(id="c1", kind=tc.MONITOR, project="swarmly", title="t",
                       chat_id=GROUP, thread_id=307)
        channel._topic_cards["c1"] = card
        channel._frozen = True
        channel._freeze_ref = "honeytoken"
        with self.assertLogs("swarmly.telegram", level="INFO") as logs:
            reply = run(channel.handle_topic_card_press(
                tc.callback_data("open", "c1"), ADMIN_ID))
        self.assertIn("frozen", reply.lower())
        self.assertTrue(any(
            "topic card press refused" in line.lower() and str(ADMIN_ID) in line
            for line in logs.output), logs.output)


if __name__ == "__main__":      # pragma: no cover
    unittest.main()
