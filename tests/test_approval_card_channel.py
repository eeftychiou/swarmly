"""#674 in the transport: one card per protected push, two taps, the same store as `/approve`.

The card is a transport behaviour, not a helper: every press here goes through
``PressPolicy.decide`` via ``handle_control_press``, and the report arrives the way the guard
sends it -- one structured row on the drift inbox.
"""

from __future__ import annotations

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from swarmly.telegram import approval_card as ac
from swarmly.telegram import control_press as cp
from swarmly.telegram import drift as dr
from swarmly.telegram import governance as gov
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


def press(data: str, user: int = ADMIN_ID) -> cp.Press:
    return cp.Press(user_id=user, data=data, at=1000.0)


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
        self.assertIn("`95de3e0`", text)                    # the short head, for the record
        self.assertNotIn(HEAD, text)                        # never the full sha to read or type
        self.assertIn("swarmly/telegram/roles/qa-tester.md", text)
        self.assertIn("asked by DeepSeek", text)
        found = flat(channel.bot.sent[0]["reply_markup"])
        self.assertIn(("✅ Approve", "ctl:approval:" + request().key, None), found)
        self.assertIn(("🔗 Open PR", None, "https://github.com/eeftychiou/swarmly/pull/671"),
                      found)

    def test_a_local_only_card_offers_no_dead_pr_button(self):
        channel = self.channel()
        run(channel._post_approval_card(request(number=0, title="", author="")))
        text = channel.bot.sent[0]["text"]
        self.assertIn("No pull request", text)
        self.assertEqual([b[0] for b in flat(channel.bot.sent[0]["reply_markup"])],
                         ["✅ Approve"])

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

    def test_two_taps_write_the_same_entry_as_approve(self):
        channel = self.channel()
        run(channel._post_approval_card(request()))
        asked = {}
        first = run(channel.handle_control_press(
            press(ac.callback_data(request())), observed=asked))
        self.assertEqual(asked.get("verdict"), cp.CONFIRM)
        self.assertIn("95de3e0", first)
        done = {}
        reply = run(channel.handle_control_press(
            press("ctl:confirm:" + asked["code"]), observed=done))
        self.assertEqual(done.get("verdict"), cp.RUN)
        self.assertIn("Approved", reply)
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
        asked = {}
        run(channel.handle_control_press(press(ac.callback_data(request())), observed=asked))
        run(channel.handle_control_press(press("ctl:confirm:" + asked["code"])))
        self.assertIn("eeftychiou/swarmly#671", channel._approvals)
        reply = run(channel._handle_approve(event(
            "/approve revoke eeftychiou/swarmly#671", author_id=ADMIN_ID,
            username="admin", is_bot=False, message_id=13)))
        self.assertIn("Revoked", reply)
        card = channel._approval_cards[request().key]
        self.assertNotIn("approved_at", card.extra)
        asked_again = {}
        run(channel.handle_control_press(press(ac.callback_data(request())),
                                         observed=asked_again))
        self.assertEqual(asked_again.get("verdict"), cp.CONFIRM)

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
            self.assertIn("`95de3e0`", text)
            self.assertIn("asked by DeepSeek", text)


if __name__ == "__main__":      # pragma: no cover
    unittest.main()
