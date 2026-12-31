"""Acceptance tests for #1091: the transport owns approval cards for protected-path PRs.

One request per PR and head lives in the shared store; the transport creates it atomically,
posts one card and one Admin-inbox line, reposts the card at the end of the topic when
review/QA/Security/CI are complete, confirms delivery (with growing retries), follows a
coordinator change, closes on a new head or a merged/closed PR, and refuses cards that are
replaced or already decided.  The shared request is read as the raw store key
``approval-request/<repo>#<n>`` so this file stays a behavioural test: it runs against the
parent commit and fails on assertions, not on imports.
"""

from __future__ import annotations

import asyncio
import copy
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from swarmly.github.watch import GitHubPollOutcome, GitHubWatcher
from swarmly.state import keys as K
from swarmly.state.store import MemoryLog, MemoryStore
from swarmly.telegram import approval_card as ac
from swarmly.telegram import control_press as cp
from swarmly.telegram import governance as gov
from swarmly.telegram import owed as owed_mod
from swarmly.telegram.owed import Row
from tests.aio import run
from tests.test_state_store import Clock as StoreClock
from tests.test_telegram_channel import ADMIN_ID, GROUP, event, make_channel, make_config

REPO = "org/app"
PR = 7
HEAD = "a" * 40
HEAD2 = "b" * 40
HEAD3 = "c" * 40
TOPIC = 42
INBOX = 50
OTHER_TOPIC = 43
PROTECTED = ".github/workflows/ci.yml"
REQUEST_KEY = f"approval-request/{REPO}#{PR}"

REVIEW = f"Verdict: merge at {HEAD[:7]}\n\n— Antigravity"
QA = f"QA: pass at {HEAD[:7]}\n— Reasonix"
SECURITY = f"Security: pass at {HEAD[:7]}\n— Antigravity"


def gate_view(head=HEAD, *, files=(PROTECTED,), mergeable="MERGEABLE",
              comments=(), checks="green", state="OPEN"):
    rollup = []
    if checks == "green":
        rollup = [{"status": "COMPLETED", "conclusion": "SUCCESS"}]
    elif checks == "red":
        rollup = [{"status": "COMPLETED", "conclusion": "FAILURE"}]
    elif checks == "pending":
        rollup = [{"status": "IN_PROGRESS"}]
    return {
        "number": PR, "title": "Fix the gate", "url": f"https://github.com/{REPO}/pull/{PR}",
        "headRefOid": head, "headRefName": "deepseek/fix", "state": state,
        "author": {"login": "DeepSeek"},
        "files": [{"path": p} for p in files],
        "mergeable": mergeable,
        "statusCheckRollup": rollup,
        "comments": [{"body": body} for body in comments],
        "commits": [{"authors": [{"login": "DeepSeek"}]}],
    }


class FakeGitHub:
    """A GitHub client the transport reads through pr_gate (and the other methods)."""

    def __init__(self):
        self.gate = gate_view()
        self.calls = []
        self.open_pr_rows = []
        self.fail_reads = False

    def pr_gate(self, repo, number):
        self.calls.append(("pr_gate", repo, number))
        if self.fail_reads:
            raise RuntimeError("gh is down")
        return copy.deepcopy(self.gate)

    def pr_view(self, repo, number):
        self.calls.append(("pr_view", repo, number))
        if self.fail_reads:
            raise RuntimeError("gh is down")
        return copy.deepcopy(self.gate)

    def pr_checks(self, repo, number):
        from swarmly.github.client import checks_from_rollup
        g = self.gate
        return checks_from_rollup(
            number=number, head_sha=g.get("headRefOid", ""),
            url=g.get("url", ""), title=g.get("title", ""),
            rollup=g.get("statusCheckRollup", []), pr_state=g.get("state", "OPEN"))

    def open_prs(self, repo, limit=30):
        if self.open_pr_rows:
            return copy.deepcopy(self.open_pr_rows)
        g = self.gate
        author = g.get("author") or {}
        return [{
            "number": int(g.get("number") or PR), "body": "Closes #1",
            "headRefOid": g.get("headRefOid", ""), "headRefName": g.get("headRefName", ""),
            "author": {"login": author.get("login", "") if isinstance(author, dict)
                       else str(author)},
            "title": g.get("title", ""),
            "files": g.get("files", []), "url": g.get("url", ""),
            "mergeable": g.get("mergeable", "MERGEABLE"),
        }]

    def pr_diff(self, repo, number):
        return ""

    def comment(self, repo, number, body):
        return True


class GroupChat:
    """One Telegram chat shared by the bots: ids, authors, edits and deletions."""

    def __init__(self):
        self.next_id = 500
        self.messages = {}

    def post(self, author, kwargs):
        self.next_id += 1
        mid = self.next_id
        row = dict(kwargs)
        row.update({"message_id": mid, "author": author,
                    "thread_id": kwargs.get("message_thread_id")})
        self.messages[mid] = row
        return mid

    def edit(self, author, mid, text, reply_markup=None):
        row = self.messages.get(int(mid))
        if row is None:
            raise RuntimeError("Bad Request: message to edit not found")
        if row.get("author") != author:
            raise RuntimeError("Bad Request: message can't be edited")
        row["text"] = text
        row["reply_markup"] = reply_markup
        return row

    def delete(self, author, mid):
        row = self.messages.get(int(mid))
        if row is None:
            raise RuntimeError("Bad Request: message to delete not found")
        if row.get("author") != author:
            raise RuntimeError("Bad Request: message can't be deleted")
        del self.messages[int(mid)]


class Bot:
    """A Telegram bot double on the shared GroupChat, with injectable send failures."""

    def __init__(self, alias, chat):
        self.alias = alias
        self.chat = chat
        self.sent = []
        self.edits = []
        self.deleted = []
        self.fail_send = None
        self.lose_reply_once = False

    async def send_message(self, **kwargs):
        if self.lose_reply_once:
            self.lose_reply_once = False
            mid = self.chat.post(self.alias, kwargs)
            self.sent.append({**kwargs, "message_id": mid})
            raise RuntimeError("timed out waiting for Telegram's reply")
        if self.fail_send is not None:
            raise self.fail_send
        mid = self.chat.post(self.alias, kwargs)
        self.sent.append({**kwargs, "message_id": mid})
        return SimpleNamespace(message_id=mid)

    async def edit_message_text(self, **kwargs):
        row = self.chat.edit(self.alias, kwargs["message_id"],
                             kwargs.get("text", kwargs.get("caption", "")),
                             kwargs.get("reply_markup"))
        self.edits.append(kwargs)
        return SimpleNamespace(message_id=kwargs["message_id"])

    async def edit_message_reply_markup(self, **kwargs):
        row = self.chat.messages.get(int(kwargs.get("message_id") or 0))
        if row is None:
            raise RuntimeError("Bad Request: message to edit not found")
        if row.get("author") != self.alias:
            raise RuntimeError("Bad Request: message can't be edited")
        row["reply_markup"] = kwargs.get("reply_markup")
        return True

    async def delete_message(self, **kwargs):
        self.chat.delete(self.alias, kwargs["message_id"])
        self.deleted.append((kwargs.get("chat_id"), int(kwargs["message_id"])))
        return True


def flat_buttons(markup):
    if not isinstance(markup, dict):
        rows = getattr(markup, "inline_keyboard", []) or []
    else:
        rows = markup.get("inline_keyboard", [])
    out = []
    for row in rows:
        for button in row:
            if isinstance(button, dict):
                out.append((button.get("text"), button.get("callback_data")))
            else:
                out.append((getattr(button, "text", None),
                            getattr(button, "callback_data", None)))
    return out


class QueueCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.store_clock = StoreClock(1_000_000.0)
        self.log = MemoryLog(self.store_clock)
        self.chat = GroupChat()

    def channel(self, alias="Claudebot", *, handle="Claude_obot", role="coordinator",
                peers=None, github=None, projects=None, claim=True, inbox=INBOX,
                chat=None):
        members = {"Claudebot": {"roles": ["coordinator"]},
                   "Reasonix": {"roles": ["developer"]}}
        projects = projects if projects is not None else {
            "app": {"repo": REPO, "cwd": str(self.tmp), "topics": [TOPIC],
                    "members": members}}
        config = make_config(
            agent={"alias": alias, "name": handle, "role": role},
            peers=peers if peers is not None else {
                "Claudebot": "Claude_obot", "Reasonix": "ReasonixBot"},
            state={"backend": "telegram", "dir": str(self.tmp)},
            github={"login": "bot", "poll_minutes": 5},
            projects=projects,
            limits={"admin_inbox_topic_id": inbox, "general_turns": "allow"},
        )
        if not peers:
            config.peers = {"Claudebot": "Claude_obot", "Reasonix": "ReasonixBot"}
        config.source_path = self.tmp / "config.yaml"
        channel = make_channel(config)
        chat = chat or self.chat
        channel.bot = Bot(alias.lower(), chat)
        store = MemoryStore(alias, self.log, clock=self.store_clock)
        channel.state_link.store = store
        channel._gh_client = github or FakeGitHub()
        channel.current_coordinator = lambda *a, **k: alias
        channel.is_coordinator = lambda c=channel, **kw: bool(
            c.state_link.store.holds_lease())
        channel.state_link.topic_for_refs = (
            lambda refs, repo=None, **kw: (GROUP, TOPIC)
            if any(str(PR) in str(r) for r in refs) else None)

        async def boot():
            await store.start()
            if claim:
                await store.claim_lease(10 ** 6)
        run(boot())
        channel._rebuild_router()
        return channel

    def start_peer(self, alias="Reasonix", handle="ReasonixBot", **kw):
        return self.channel(alias=alias, handle=handle, role="developer",
                            claim=False, **kw)

    def record(self, channel):
        run(channel.state_link.store.refresh())
        return channel.state_link.store.read(REQUEST_KEY)

    def cards(self, chat, *, thread=TOPIC):
        out = []
        for row in chat.messages.values():
            if row.get("thread_id") != thread:
                continue
            text = str(row.get("text", ""))
            if text.startswith(("⚙️ 🔑 Approval needed", "⚙️ 🔑 Conflict",
                                "⚙️ 🔑 Quarantine release", "🔐", "⚠️ Conflict",
                                "✅ Approval")):
                out.append(row)
        return out

    def inbox(self, chat):
        return [row for row in chat.messages.values()
                if row.get("thread_id") == INBOX]

    def approve_button(self, row):
        return [data for label, data in flat_buttons(row.get("reply_markup"))
                if "Approve" in str(label or "")]

    def press(self, channel, head=HEAD, *, at=1000.0):
        req = ac.Request(repo=REPO, head=head, number=PR, files=(PROTECTED,))
        return run(channel.handle_control_press(
            cp.Press(user_id=ADMIN_ID, data=ac.callback_data(req), at=at),
            observed={}))

    def refresh(self, *channels):
        async def go():
            for channel in channels:
                channel.state_link.store.refresh()
        run(go())

    def tick(self, channel, now):
        return run(channel._approvals_tick(now=now))

    def sync_inbox(self, channel, now=1000.0):
        return run(channel._sync_admin_inbox(now=now))


class SequenceTests(QueueCase):
    def test_the_pr_1090_sequence_one_card_one_inbox_line_and_ready_at_the_end(self):
        github = FakeGitHub()
        github.gate = gate_view(checks="pending")
        channel = self.channel(github=github)
        run(channel._approval_check_pr(REPO, PR, now=1000.0))

        cards = self.cards(self.chat)
        inbox = self.inbox(self.chat)
        self.assertEqual(len(cards), 1, cards)
        self.assertEqual(len(inbox), 1, inbox)
        first_id = cards[0]["message_id"]
        self.assertIn(f"/{TOPIC}/{first_id}", inbox[0]["text"])
        text = cards[0]["text"].lower()
        self.assertIn("still missing", text)
        self.assertIn("review", text)
        self.assertIn("qa", text)
        self.assertNotIn("ready for your approval", text)
        recorded = self.record(channel)
        self.assertIsInstance(recorded, dict)
        self.assertEqual(recorded.get("state"), "waiting")
        self.assertEqual(recorded.get("head"), HEAD)

        # Review, QA and Security pass; CI is green.
        github.gate = gate_view(comments=(REVIEW, QA, SECURITY), checks="green")
        self.tick(channel, 1010.0)

        cards = self.cards(self.chat)
        inbox = self.inbox(self.chat)
        self.assertEqual(len(cards), 1, cards)
        self.assertEqual(len(inbox), 1, inbox)
        ready = cards[0]
        self.assertNotEqual(ready["message_id"], first_id)
        self.assertGreater(ready["message_id"], first_id)
        self.assertIn("ready for your approval", ready["text"].lower())
        self.assertTrue(self.approve_button(ready), "the ready card offers Approve")
        self.assertIn(f"/{TOPIC}/{ready['message_id']}", inbox[0]["text"])
        self.assertIn("ready for your approval", inbox[0]["text"].lower())
        self.assertNotIn(first_id, self.chat.messages,
                         "the earlier card copy was removed")
        self.assertEqual(self.record(channel).get("state"), "ready")

        # The coordinator asks for /approve in the topic: the transport adds the card link.
        ask = event(f"please /approve {REPO}#{PR} {HEAD[:7]}",
                    author_id=303, username="ReasonixBot", is_bot=True,
                    thread_id=TOPIC, message_id=901)
        run(channel.handle_event(ask))
        notices = [str(s.get("text") or "") for s in channel._test_sender.sent]
        self.assertTrue(any(f"/{TOPIC}/{ready['message_id']}" in text
                            for text in notices), notices)
        self.assertEqual(len(self.inbox(self.chat)), 1,
                         "asking for /approve opens no second inbox line")

        rows = [row for row in channel.owed_store().open_rows()
                if row.kind == "admin" and row.item == f"#{PR}"]
        self.assertEqual(len(rows), 1, [row.line() for row in rows])
        self.assertIn("approval", rows[0].owes.lower())
        self.assertEqual(len(self.inbox(self.chat)), 1,
                         "one Admin inbox line for the PR and no owed summary line")


class AtomicCreationTests(QueueCase):
    def test_two_checks_at_the_same_moment_give_one_card_and_one_inbox_line(self):
        github = FakeGitHub()
        github.gate = gate_view(checks="pending")
        channel = self.channel(github=github)

        async def both():
            await asyncio.gather(
                channel._approval_check_pr(REPO, PR, now=1000.0),
                channel._approval_check_pr(REPO, PR, now=1000.0),
            )
        run(both())
        self.assertEqual(len(self.cards(self.chat)), 1, self.chat.messages)
        self.assertEqual(len(self.inbox(self.chat)), 1, self.chat.messages)
        recorded = self.record(channel)
        self.assertIsInstance(recorded, dict)
        self.assertEqual(len(recorded.get("requests") or {}), 1)


class DeliveryTests(QueueCase):
    def test_failed_card_and_fallback_retry_with_growing_pauses_then_deliver_once(self):
        github = FakeGitHub()
        github.gate = gate_view(checks="pending")
        channel = self.channel(github=github)
        channel.bot.fail_send = RuntimeError("Telegram is down")
        original_send = channel.send

        async def broken_send(*args, **kwargs):
            raise RuntimeError("fallback is down too")
        channel.send = broken_send
        run(channel._approval_check_pr(REPO, PR, now=1000.0))

        recorded = self.record(channel)
        self.assertIsInstance(recorded, dict)
        entry = (recorded.get("requests") or {}).get(HEAD) or {}
        card_state = entry.get("card") or {}
        self.assertIsNone(card_state.get("message_id"))
        self.assertEqual(card_state.get("attempts"), 1)
        first_next = float(card_state.get("next_try") or 0.0)
        self.assertGreater(first_next, 1000.0)
        self.assertEqual(self.cards(self.chat), [])
        self.assertEqual(self.inbox(self.chat), [])

        # A second failure pauses longer; the bot's status says the card is still queued.
        self.tick(channel, first_next + 1.0)
        recorded = self.record(channel)
        entry = (recorded.get("requests") or {}).get(HEAD) or {}
        card_state = entry.get("card") or {}
        self.assertEqual(card_state.get("attempts"), 2)
        second_next = float(card_state.get("next_try") or 0.0)
        self.assertGreater(second_next - (first_next + 1.0),
                           first_next - 1000.0)
        snap = channel.status_snapshot(now=first_next + 1.0)
        pending = list(getattr(snap, "pending_approvals", None) or [])
        self.assertTrue(any("queued" in str(row.get("status") or "").lower()
                            for row in pending), pending)
        self.assertTrue(any("fail" in str(row.get("summary") or "").lower()
                            or "send" in str(row.get("summary") or "").lower()
                            for row in pending), pending)

        # Telegram comes back: one card with a message id, one inbox line.
        channel.bot.fail_send = None
        channel.send = original_send
        self.tick(channel, second_next + 1.0)
        cards = self.cards(self.chat)
        self.assertEqual(len(cards), 1, self.chat.messages)
        self.assertIsInstance(cards[0]["message_id"], int)
        inbox = self.inbox(self.chat)
        self.assertEqual(len(inbox), 1, self.chat.messages)
        self.assertIn(f"/{TOPIC}/{cards[0]['message_id']}", inbox[0]["text"])
        recorded = self.record(channel)
        entry = (recorded.get("requests") or {}).get(HEAD) or {}
        self.assertEqual((entry.get("card") or {}).get("message_id"),
                         cards[0]["message_id"])

    def test_failed_card_posts_the_fallback_once_and_retires_it_on_recovery(self):
        github = FakeGitHub()
        github.gate = gate_view(checks="pending")
        channel = self.channel(github=github)
        fallbacks = []
        retired = []

        class Accepted:
            def __init__(self, mid):
                self.message_id = mid

        async def sender(payload, reply_to_message_id=None):
            fallbacks.append(payload)
            return Accepted(900 + len(fallbacks))

        async def fake_delete(**kwargs):
            retired.append((kwargs["chat_id"], kwargs["message_id"]))
            self.chat.messages.pop(int(kwargs["message_id"]), None)
            return True

        channel._sender = sender
        channel.bot.delete_message = fake_delete
        channel.bot.fail_send = RuntimeError("button send is down")
        run(channel._approval_check_pr(REPO, PR, now=1000.0))
        self.assertEqual(len(fallbacks), 1, "the fallback is sent once")
        recorded = self.record(channel)
        entry = (recorded.get("requests") or {}).get(HEAD) or {}
        self.assertTrue((entry.get("card") or {}).get("fallback_sent"))
        self.assertEqual((entry.get("card") or {}).get("fallback_message_id"), 901)

        # The retry still fails to send the button card; no second fallback copy appears.
        self.tick(channel, 1031.0)
        self.assertEqual(len(fallbacks), 1, "the fallback is never repeated")
        self.assertEqual(self.inbox(self.chat), [])

        # Telegram recovers: one confirmed card and the fallback line is retired.
        channel.bot.fail_send = None
        self.tick(channel, 1100.0)
        cards = self.cards(self.chat)
        self.assertEqual(len(cards), 1, self.chat.messages)
        self.assertIsInstance(cards[0]["message_id"], int)
        self.assertEqual(len(self.inbox(self.chat)), 1)
        self.assertIn((GROUP, 901), retired, retired)
        recorded = self.record(channel)
        entry = (recorded.get("requests") or {}).get(HEAD) or {}
        self.assertFalse((entry.get("card") or {}).get("fallback_sent"))
        self.assertIsNone((entry.get("card") or {}).get("fallback_message_id"))

    def test_a_failed_ready_repost_with_a_live_card_posts_no_fallback(self):
        github = FakeGitHub()
        github.gate = gate_view(checks="pending")
        channel = self.channel(github=github)
        run(channel._approval_check_pr(REPO, PR, now=1000.0))
        self.assertEqual(len(self.cards(self.chat)), 1)
        github.gate = gate_view(comments=(REVIEW, QA, SECURITY), checks="green")
        channel.bot.fail_send = RuntimeError("button send is down")
        before = len(channel._test_sender.sent)
        self.tick(channel, 1010.0)
        fallbacks = [str(row.get("text") or "")
                     for row in channel._test_sender.sent[before:]]
        self.assertFalse([text for text in fallbacks
                          if "Approve button could not be delivered" in text],
                         fallbacks)
        self.assertEqual(len(self.cards(self.chat)), 1)
        recorded = self.record(channel)
        entry = (recorded.get("requests") or {}).get(HEAD) or {}
        self.assertFalse((entry.get("card") or {}).get("fallback_sent"))

    def test_a_forged_peer_observation_never_adopts_or_deletes_another_message(self):
        github = FakeGitHub()
        github.gate = gate_view(checks="pending")
        channel = self.channel(github=github)
        peer = self.start_peer(github=github)
        # An admin message in the same topic, not a card this bot may edit or delete.
        admin_mid = 401
        self.chat.messages[admin_mid] = {
            "message_id": admin_mid, "author": "admin", "thread_id": TOPIC,
            "text": "admin note", "reply_markup": None}
        run(channel._approval_check_pr(REPO, PR, now=1000.0))
        card = self.cards(self.chat)[0]
        # A peer reports the admin message id as if it were a card from this bot.
        forged = event(card["text"], author_id=303, username="Claude_obot",
                       is_bot=True, thread_id=TOPIC, message_id=admin_mid)
        run(peer.handle_event(forged))
        self.tick(channel, 1010.0)
        self.assertIn(admin_mid, self.chat.messages,
                      "a message not owned by this bot is never deleted")
        self.assertEqual(self.chat.messages[admin_mid]["text"], "admin note")
        self.assertEqual(self.cards(self.chat)[0]["message_id"], card["message_id"])
        recorded = self.record(channel)
        entry = (recorded.get("requests") or {}).get(HEAD) or {}
        self.assertIn(admin_mid, list((entry.get("card") or {}).get("rejected_ids")
                                      or []))

    def test_a_lost_send_reply_duplicate_is_found_and_removed(self):
        github = FakeGitHub()
        github.gate = gate_view(checks="pending")
        channel = self.channel(github=github)
        peer = self.start_peer(github=github)
        channel.bot.lose_reply_once = True
        original_send = channel.send

        async def broken_send(*args, **kwargs):
            raise RuntimeError("fallback down")
        channel.send = broken_send
        run(channel._approval_check_pr(REPO, PR, now=1000.0))
        lost = self.cards(self.chat)
        self.assertEqual(len(lost), 1)
        lost_id = lost[0]["message_id"]
        recorded = self.record(channel)
        entry = (recorded.get("requests") or {}).get(HEAD) or {}
        self.assertIsNone((entry.get("card") or {}).get("message_id"))

        # The retry happens before any peer reports the lost message: a duplicate is posted.
        channel.send = original_send
        self.tick(channel, 1031.0)
        self.assertEqual(len(self.cards(self.chat)), 2, self.chat.messages)
        current = [row for row in self.cards(self.chat)
                   if row["message_id"] != lost_id]
        self.assertEqual(len(current), 1)
        current_id = current[0]["message_id"]

        # Peers see both card copies and record what they saw; the owner removes the duplicate.
        for row in self.cards(self.chat):
            seen = event(row["text"], author_id=303, username="Claude_obot",
                         is_bot=True, thread_id=TOPIC, message_id=row["message_id"])
            run(peer.handle_event(seen))
        self.tick(channel, 1040.0)
        remaining = self.cards(self.chat)
        self.assertEqual(len(remaining), 1, remaining)
        self.assertEqual(remaining[0]["message_id"], current_id)
        self.assertNotIn(lost_id, self.chat.messages)
        self.assertEqual(len(self.inbox(self.chat)), 1)
        self.assertIn(f"/{TOPIC}/{current_id}", self.inbox(self.chat)[0]["text"])
        recorded = self.record(channel)
        entry = (recorded.get("requests") or {}).get(HEAD) or {}
        self.assertEqual((entry.get("card") or {}).get("message_id"), current_id)


class RestartTests(QueueCase):
    def test_restart_before_sending_delivers_exactly_one_card(self):
        github = FakeGitHub()
        github.gate = gate_view(checks="pending")
        first = self.channel(github=github)
        first.bot.fail_send = RuntimeError("Telegram is down")
        original_send = first.send

        async def broken_send(*args, **kwargs):
            raise RuntimeError("fallback down")
        first.send = broken_send
        run(first._approval_check_pr(REPO, PR, now=1000.0))
        self.assertEqual(self.cards(self.chat), [])
        recorded = self.record(first)
        entry = (recorded.get("requests") or {}).get(HEAD) or {}
        due = float((entry.get("card") or {}).get("next_try") or 0.0)

        second = self.channel(alias="Claudebot", handle="Claude_obot", github=github)
        self.tick(second, due + 1.0)
        self.assertEqual(len(self.cards(self.chat)), 1, self.chat.messages)
        self.assertEqual(len(self.inbox(self.chat)), 1, self.chat.messages)

    def test_restart_after_sending_reuses_the_card_and_press_records_once(self):
        github = FakeGitHub()
        channel = self.channel(github=github)
        run(channel._approval_check_pr(REPO, PR, now=1000.0))
        cards = self.cards(self.chat)
        self.assertEqual(len(cards), 1)
        card_id = cards[0]["message_id"]

        again = self.channel(alias="Claudebot", handle="Claude_obot", github=github)
        self.tick(again, 1005.0)
        self.assertEqual(len(self.cards(self.chat)), 1,
                         "restart must reuse the stored card, not post a second")
        self.assertEqual(self.cards(self.chat)[0]["message_id"], card_id)
        self.assertEqual(len(self.inbox(self.chat)), 1)

        self.press(again, HEAD, at=1006.0)
        self.tick(again, 1006.0 + ac.UNDO_SECONDS + 1.0)
        self.assertIn(f"{REPO}#{PR}", again._approvals)
        self.assertTrue(gov.has_approval(again._approvals, HEAD,
                                         pr_repo=REPO, pr_number=PR))

    def test_restart_during_a_lost_send_reply_adopts_the_observed_card(self):
        github = FakeGitHub()
        first = self.channel(github=github)
        peer = self.start_peer(github=github)
        first.bot.lose_reply_once = True
        original_send = first.send

        async def broken_send(*args, **kwargs):
            raise RuntimeError("fallback down")
        first.send = broken_send
        run(first._approval_check_pr(REPO, PR, now=1000.0))
        lost = self.cards(self.chat)
        self.assertEqual(len(lost), 1)
        lost_id = lost[0]["message_id"]
        run(peer.handle_event(event(lost[0]["text"], author_id=303,
                                    username="Claude_obot", is_bot=True,
                                    thread_id=TOPIC, message_id=lost_id)))

        again = self.channel(alias="Claudebot", handle="Claude_obot", github=github)
        again.send = original_send
        self.tick(again, 1031.0)
        self.assertEqual(len(self.cards(self.chat)), 1, self.chat.messages)
        self.assertEqual(self.cards(self.chat)[0]["message_id"], lost_id)


class HeadChangeTests(QueueCase):
    def test_a_new_head_replaces_the_old_card_and_the_old_approval_never_counts(self):
        github = FakeGitHub()
        channel = self.channel(github=github)
        run(channel._approval_check_pr(REPO, PR, now=1000.0))
        old_cards = self.cards(self.chat)
        self.assertEqual(len(old_cards), 1)
        old_id = old_cards[0]["message_id"]

        github.gate = gate_view(head=HEAD2, checks="pending")
        run(channel._approval_check_pr(REPO, PR, now=1010.0))
        recorded = self.record(channel)
        self.assertEqual(recorded.get("head"), HEAD2)
        self.assertEqual((recorded.get("requests") or {}).get(HEAD, {}).get("state"),
                         "replaced")
        cards = self.cards(self.chat)
        self.assertEqual(len(cards), 1, self.chat.messages)
        new_id = cards[0]["message_id"]
        self.assertNotEqual(new_id, old_id)
        self.assertNotIn(old_id, self.chat.messages)
        self.assertEqual(len(self.inbox(self.chat)), 1)
        self.assertIn(f"/{TOPIC}/{new_id}", self.inbox(self.chat)[0]["text"])
        # No approval exists for the new head yet: the new card asks for it.
        self.assertEqual((recorded.get("requests") or {}).get(HEAD2, {}).get("state"),
                         "waiting")
        self.assertTrue(gov.has_approval(channel._approvals, HEAD,
                                         pr_repo=REPO, pr_number=PR) is False)
        self.assertFalse(gov.has_approval(channel._approvals, HEAD2,
                                          pr_repo=REPO, pr_number=PR))

        # An approval recorded for the old head does not count for the new head.
        async def record_old():
            await channel.state_link.store.write(
                K.GOVERNANCE_APPROVALS,
                {f"{REPO}#{PR}": {"repo": REPO, "number": PR, "head": HEAD,
                                  "approved_by": ADMIN_ID, "approved_at": "t"}})
        run(record_old())
        run(channel._approval_check_pr(REPO, PR, now=1020.0))
        recorded = self.record(channel)
        self.assertEqual((recorded.get("requests") or {}).get(HEAD2, {}).get("state"),
                         "waiting")
        self.assertFalse(gov.has_approval(channel._approvals, HEAD2,
                                          pr_repo=REPO, pr_number=PR))
        self.assertEqual(len(self.cards(self.chat)), 1,
                         "an old-head approval must not open or close the new card")

    def test_a_new_head_without_protected_paths_closes_everything_and_asks_nothing(self):
        github = FakeGitHub()
        channel = self.channel(github=github)
        run(channel._approval_check_pr(REPO, PR, now=1000.0))
        self.assertEqual(len(self.cards(self.chat)), 1)
        self.assertEqual(len(self.inbox(self.chat)), 1)

        github.gate = gate_view(head=HEAD2, files=("docs/notes.md",), checks="green")
        run(channel._approval_check_pr(REPO, PR, now=1010.0))
        self.assertEqual(self.cards(self.chat), [])
        self.assertEqual(self.inbox(self.chat), [])
        recorded = self.record(channel)
        self.assertEqual(recorded.get("head"), HEAD2)
        self.assertEqual(recorded.get("state"), "closed")
        rows = [row for row in channel.owed_store().open_rows()
                if row.kind == "admin" and row.item == f"#{PR}"]
        self.assertEqual(rows, [], [row.line() for row in rows])


class MergeabilityTests(QueueCase):
    def test_unknown_then_conflict_keeps_the_request_and_says_why_it_waits(self):
        github = FakeGitHub()
        github.gate = gate_view(mergeable="UNKNOWN", checks="pending")
        channel = self.channel(github=github)
        run(channel._approval_check_pr(REPO, PR, now=1000.0))
        recorded = self.record(channel)
        self.assertIsInstance(recorded, dict)
        self.assertEqual(recorded.get("state"), "waiting")
        entry = (recorded.get("requests") or {}).get(HEAD) or {}
        self.assertIn("merge", str(entry.get("wait_reason") or "").lower())
        cards = self.cards(self.chat)
        self.assertEqual(len(cards), 1, self.chat.messages)
        self.assertIn("wait", cards[0]["text"].lower())
        self.assertTrue(self.approve_button(cards[0]),
                        "mergeability unknown still allows early approval")

        github.gate = gate_view(mergeable="CONFLICTING", checks="pending")
        self.tick(channel, 1010.0)
        recorded = self.record(channel)
        self.assertEqual(recorded.get("state"), "waiting")
        cards = self.cards(self.chat)
        self.assertEqual(len(cards), 1, "conflict keeps the one card")
        self.assertIn("conflict", cards[0]["text"].lower())
        self.assertFalse(self.approve_button(cards[0]),
                         "only a conflict withholds Approve")

        github.gate = gate_view(comments=(REVIEW, QA, SECURITY), checks="green")
        self.tick(channel, 1020.0)
        recorded = self.record(channel)
        self.assertEqual(recorded.get("state"), "ready")
        self.assertEqual(len(self.cards(self.chat)), 1)
        self.assertTrue(self.approve_button(self.cards(self.chat)[0]))

    def test_github_unreadable_still_offers_approval_on_the_card(self):
        github = FakeGitHub()
        github.fail_reads = True
        channel = self.channel(github=github)
        req = ac.Request(repo=REPO, head=HEAD, number=PR, files=(PROTECTED,),
                         title="Fix the gate", branch="deepseek/fix", asked_by="DeepSeek")
        run(channel._approval_shared_check_pr(
            REPO, PR, now=1000.0, fallback_request=req))
        recorded = self.record(channel)
        self.assertEqual(recorded.get("state"), "waiting")
        entry = (recorded.get("requests") or {}).get(HEAD) or {}
        self.assertIn("could not be read", str(entry.get("wait_reason") or "").lower())
        cards = self.cards(self.chat)
        self.assertEqual(len(cards), 1, self.chat.messages)
        self.assertIn("wait", cards[0]["text"].lower())
        self.assertTrue(self.approve_button(cards[0]),
                        "an unreadable GitHub must not stop early approval")

    def test_a_failed_ready_repost_does_not_claim_ready_after_ci_goes_red(self):
        github = FakeGitHub()
        github.gate = gate_view(checks="pending")
        channel = self.channel(github=github)
        run(channel._approval_check_pr(REPO, PR, now=1000.0))
        self.assertEqual(len(self.cards(self.chat)), 1)
        github.gate = gate_view(comments=(REVIEW, QA, SECURITY), checks="green")
        channel.bot.fail_send = RuntimeError("Telegram is down")
        original = channel.send

        async def broken_send(*a, **k):
            raise RuntimeError("fallback is down")
        channel.send = broken_send
        self.tick(channel, 1010.0)
        recorded = self.record(channel)
        entry = (recorded.get("requests") or {}).get(HEAD) or {}
        self.assertEqual((entry.get("card") or {}).get("pending"), "ready")

        # CI turns red while the ready re-post is still queued; the retry must not say Ready.
        github.gate = gate_view(checks="red")
        channel.bot.fail_send = None
        channel.send = original
        self.tick(channel, 1100.0)
        texts = [str(row.get("text", "")).lower() for row in self.cards(self.chat)]
        self.assertEqual(len(texts), 1, self.chat.messages)
        self.assertFalse(any("ready for your approval" in text for text in texts),
                         texts)
        recorded = self.record(channel)
        entry = (recorded.get("requests") or {}).get(HEAD) or {}
        self.assertEqual(recorded.get("state"), "waiting")
        self.assertEqual((entry.get("card") or {}).get("pending"), "")
        self.assertFalse(gov.has_approval(channel._approvals, HEAD,
                                          pr_repo=REPO, pr_number=PR))


class CoordinatorChangeTests(QueueCase):
    def test_coordinator_change_and_change_back_keeps_one_working_card(self):
        github = FakeGitHub()
        only = {"app": {"repo": REPO, "cwd": str(self.tmp), "topics": [TOPIC],
                        "members": {"Claudebot": {"roles": ["coordinator"]},
                                    "Reasonix": {"roles": ["developer"]}}}}
        first = self.channel(alias="Claudebot", handle="Claude_obot", github=github,
                             projects=only)
        second = self.channel(alias="Reasonix", handle="ReasonixBot", role="developer",
                              github=github, projects=only, claim=False)
        run(first._approval_check_pr(REPO, PR, now=1000.0))
        first_card = self.cards(self.chat)[0]["message_id"]
        self.assertEqual(len(self.inbox(self.chat)), 1)

        async def move_lease(to, *stores):
            for store in (first.state_link.store, second.state_link.store):
                await store.refresh()
            await to.state_link.store.claim_lease(10 ** 6)
            for store in (first.state_link.store, second.state_link.store):
                await store.refresh()
        run(first.state_link.store.release_lease())
        run(move_lease(second, first.state_link.store, second.state_link.store))
        self.tick(second, 1010.0)
        recorded = self.record(second)
        self.assertEqual(recorded.get("owner"), "reasonix")
        self.tick(first, 1011.0)
        cards = self.cards(self.chat)
        self.assertEqual(len(cards), 1, self.chat.messages)
        second_card = cards[0]["message_id"]
        self.assertNotEqual(second_card, first_card)
        self.assertTrue(self.approve_button(cards[0]))
        # The old coordinator closes its copy and cannot decide from it.
        old = self.chat.messages.get(first_card)
        self.assertTrue(old is None or not self.approve_button(old),
                        "the old coordinator's card is closed")
        reply = self.press(first, HEAD, at=1012.0)
        self.assertIn("replace", reply.lower())
        self.assertEqual(first._approvals, {})
        self.assertEqual(len(self.inbox(self.chat)), 1, self.chat.messages)
        self.assertIn(f"/{TOPIC}/{second_card}",
                      [row for row in self.inbox(self.chat)][0]["text"])

        # Change back: the first coordinator posts the one working card again.
        run(second.state_link.store.release_lease())
        run(move_lease(first, first.state_link.store, second.state_link.store))
        # The second bot closed its copy when the first took over.
        self.tick(first, 1020.0)
        self.tick(second, 1021.0)
        live_cards = [row for row in self.cards(self.chat)
                      if self.approve_button(row)]
        self.assertEqual(len(live_cards), 1, self.chat.messages)
        self.assertEqual(live_cards[0]["author"], "claudebot")
        live_inbox = self.inbox(self.chat)
        self.assertEqual(len(live_inbox), 1, live_inbox)
        self.assertIn(f"/{TOPIC}/{live_cards[0]['message_id']}", live_inbox[0]["text"])
        self.assertIsNone(self.chat.messages.get(second_card))


class DeletedMessageTests(QueueCase):
    def test_card_or_inbox_line_deleted_by_hand_is_sent_again_while_open(self):
        github = FakeGitHub()
        channel = self.channel(github=github)
        run(channel._approval_check_pr(REPO, PR, now=1000.0))
        card = self.cards(self.chat)[0]
        del self.chat.messages[card["message_id"]]

        self.tick(channel, 1010.0)
        cards = self.cards(self.chat)
        self.assertEqual(len(cards), 1, self.chat.messages)
        self.assertNotEqual(cards[0]["message_id"], card["message_id"])
        inbox = self.inbox(self.chat)
        self.assertEqual(len(inbox), 1)
        self.assertIn(f"/{TOPIC}/{cards[0]['message_id']}", inbox[0]["text"])

        del self.chat.messages[inbox[0]["message_id"]]
        self.tick(channel, 1020.0)
        self.sync_inbox(channel, now=1020.0)
        inbox = self.inbox(self.chat)
        self.assertEqual(len(inbox), 1, self.chat.messages)
        self.assertIn(f"/{TOPIC}/{cards[0]['message_id']}", inbox[0]["text"])


class ClosedPrTests(QueueCase):
    def _closes_on_state(self, state):
        github = FakeGitHub()
        channel = self.channel(github=github)
        run(channel._approval_check_pr(REPO, PR, now=1000.0))
        self.assertEqual(len(self.cards(self.chat)), 1)
        self.assertEqual(len(self.inbox(self.chat)), 1)

        github.gate = gate_view(state=state)
        self.tick(channel, 1010.0)
        self.assertEqual(self.cards(self.chat), [],
                         "a merged/closed PR leaves no live card")
        self.assertEqual(self.inbox(self.chat), [])
        recorded = self.record(channel)
        self.assertEqual(recorded.get("state"), "closed")
        self.assertEqual(str(recorded.get("closed_reason") or "").lower(),
                         state.lower())
        rows = [row for row in channel.owed_store().open_rows()
                if row.kind == "admin" and row.item == f"#{PR}"]
        self.assertEqual(rows, [], [row.line() for row in rows])

    def test_a_merged_pr_closes_card_inbox_line_and_owed_line(self):
        self._closes_on_state("MERGED")

    def test_a_closed_pr_closes_card_inbox_line_and_owed_line(self):
        self._closes_on_state("CLOSED")


class PollOnlyTests(QueueCase):
    def test_a_pr_no_bot_ever_mentions_gets_its_card_through_the_poll(self):
        github = FakeGitHub()
        github.gate = gate_view(checks="pending")
        channel = self.channel(github=github)
        watcher = GitHubWatcher(
            channel.config, client=github, state_path=self.tmp / "gh.json",
            channel=channel)
        project = SimpleNamespace(repo=REPO, key="app")
        run(watcher._check_new_prs(project, None, GitHubPollOutcome()))
        self.assertEqual(len(self.cards(self.chat)), 1, self.chat.messages)
        self.assertEqual(len(self.inbox(self.chat)), 1, self.chat.messages)
        recorded = self.record(channel)
        self.assertIsInstance(recorded, dict)
        self.assertEqual(recorded.get("state"), "waiting")


class UpgradeDuplicateTests(QueueCase):
    def test_a_pre_upgrade_card_for_an_approved_head_no_longer_offers_a_decision(self):
        github = FakeGitHub()
        channel = self.channel(github=github)
        # A card posted by the old code (before the shared request existed).
        channel.is_coordinator = lambda: False
        req = ac.Request(repo=REPO, head=HEAD, number=PR, files=(PROTECTED,),
                         title="Fix the gate", branch="deepseek/fix", asked_by="DeepSeek")
        channel.bot = Bot("claudebot", self.chat)
        run(channel._post_approval_card(req, now=1000.0))
        old = self.cards(self.chat)[0]
        self.assertTrue(self.approve_button(old))

        # The admin's approval was recorded elsewhere (another duplicate/card or /approve).
        async def write_approval():
            await channel.state_link.store.write(
                K.GOVERNANCE_APPROVALS,
                {f"{REPO}#{PR}": {"repo": REPO, "number": PR, "head": HEAD,
                                  "approved_by": ADMIN_ID, "approved_at": "t"}})
        channel.is_coordinator = lambda: True
        run(write_approval())
        channel._mirror_approvals({f"{REPO}#{PR}": {
            "repo": REPO, "number": PR, "head": HEAD,
            "approved_by": ADMIN_ID, "approved_at": "t"}})
        self.tick(channel, 1010.0)
        old_row = self.chat.messages.get(old["message_id"])
        self.assertTrue(old_row is None or not self.approve_button(old_row),
                        "the decided duplicate lost its buttons")
        reply = self.press(channel, HEAD, at=1011.0)
        self.assertIn("already approved", reply.lower())
        self.assertEqual(len(channel._approvals), 1)


class BotWordsTests(QueueCase):
    def test_a_bot_wait_or_sentence_links_to_the_card_and_opens_no_second_line(self):
        github = FakeGitHub()
        channel = self.channel(github=github)
        # A bot WAIT before the shared request existed.
        said = channel.apply_wait_lines(
            f"WAIT admin approval of #{PR} from admin",
            event("x", thread_id=TOPIC, message_id=800, is_bot=True,
                  author_id=303, username="ReasonixBot"))
        self.assertTrue(said)
        run(channel.state_link.store.refresh())
        pre = [row for row in channel.owed_store().open_rows()
               if row.kind == "admin" and row.item == f"#{PR}"]
        self.assertEqual(len(pre), 1, [row.line() for row in pre])

        run(channel._approval_check_pr(REPO, PR, now=1000.0))
        card = self.cards(self.chat)[0]
        rows = [row for row in channel.owed_store().open_rows()
                if row.kind == "admin" and row.item == f"#{PR}"]
        self.assertEqual(len(rows), 1, [row.line() for row in rows])
        self.assertIn("approval", rows[0].owes.lower())

        said2 = channel.apply_wait_lines(
            f"WAIT admin approval of #{PR} from admin",
            event("x", thread_id=TOPIC, message_id=801, is_bot=True,
                  author_id=303, username="ReasonixBot"))
        self.assertIn(f"/{TOPIC}/{card['message_id']}", said2)
        rows = [row for row in channel.owed_store().open_rows()
                if row.kind == "admin" and row.item == f"#{PR}"]
        self.assertEqual(len(rows), 1, [row.line() for row in rows])

        # A bot sentence that names the approval opens no separate Admin-inbox owed line.
        sentence = Row(kind="admin", item=f"#{PR}", debtor="admin",
                       owes="an answer about approving the gate",
                       key_extra=f"tg-{TOPIC}#q1", repo=REPO,
                       topic=f"tg-{TOPIC}",
                       opened_by=f"question: admin approval repo={REPO}")
        channel.owed_store().save_all([sentence])
        self.sync_inbox(channel, now=1010.0)
        self.assertEqual(len(self.inbox(self.chat)), 1, self.chat.messages)
        self.assertFalse([key for key in channel._inbox_links
                          if key.startswith("owed:")], channel._inbox_links)



class QueueSwitchTests(QueueCase):
    def test_approval_queue_off_keeps_the_legacy_local_card_path(self):
        github = FakeGitHub()
        projects = {"app": {"repo": REPO, "cwd": str(self.tmp), "topics": [TOPIC],
                            "members": {"Claudebot": {"roles": ["coordinator"]}},
                            "approval_queue": False}}
        channel = self.channel(github=github, projects=projects)
        run(channel._approval_check_pr(REPO, PR, now=1000.0))
        self.assertIsNone(self.record(channel),
                          "the switch off must not create a shared request")
        self.assertEqual(len(self.cards(self.chat)), 1)



class AskLinkTests(QueueCase):
    @staticmethod
    def _link_notices(channel):
        return [str(row.get("text") or "") for row in channel._test_sender.sent
                if str(row.get("text") or "").startswith(
                    ("⚙️ 🔑 Approval card:", "🔐 Approval card:"))]

    def test_the_transports_own_reply_asking_for_approve_gets_the_card_link(self):
        github = FakeGitHub()
        channel = self.channel(github=github)
        run(channel._approval_check_pr(REPO, PR, now=1000.0))
        card = self.cards(self.chat)[0]
        run(channel.send(f"please /approve {REPO}#{PR} {HEAD[:7]}", chat_id=GROUP,
                         thread_id=TOPIC, token=True))
        notices = self._link_notices(channel)
        self.assertEqual(len(notices), 1, notices)
        self.assertIn(f"/{TOPIC}/{card['message_id']}", notices[0])
        self.assertEqual(len(self.inbox(self.chat)), 1)

    def test_prose_notices_and_text_with_the_link_add_no_second_card_link(self):
        from swarmly.telegram.admin_inbox import message_link
        github = FakeGitHub()
        channel = self.channel(github=github)
        run(channel._approval_check_pr(REPO, PR, now=1000.0))
        card = self.cards(self.chat)[0]
        link = message_link(GROUP, TOPIC, card["message_id"])
        run(channel.send(f"please approve {REPO}#{PR} {HEAD[:7]}", chat_id=GROUP,
                         thread_id=TOPIC, token=True))
        run(channel.send(f"please /approve {REPO}#{PR} {HEAD[:7]} — card: {link}",
                         chat_id=GROUP, thread_id=TOPIC, token=True))
        run(channel.send(f"/approve {REPO}#{PR} {HEAD[:7]}", chat_id=GROUP,
                         thread_id=TOPIC, notice=True, token=False))
        self.assertEqual(self._link_notices(channel), [])



class TypedApproveTests(QueueCase):
    def test_typed_approve_closes_the_request_and_revoke_reopens_it(self):
        github = FakeGitHub()
        channel = self.channel(github=github)
        channel._wake_for_approval = lambda *a, **kw: None
        run(channel._approval_check_pr(REPO, PR, now=1000.0))
        self.assertEqual(len(self.inbox(self.chat)), 1)
        run(channel._handle_approve(event(
            f"/approve {REPO}#{PR} {HEAD}", author_id=ADMIN_ID, username="admin",
            is_bot=False, thread_id=TOPIC, message_id=950)))
        recorded = self.record(channel)
        self.assertEqual((recorded.get("requests") or {}).get(HEAD, {}).get("state"),
                         "approved")
        self.assertFalse(self.approve_button(self.cards(self.chat)[0]))
        self.assertEqual(self.inbox(self.chat), [])
        rows = [row for row in channel.owed_store().open_rows()
                if row.kind == "admin" and row.item == f"#{PR}"]
        self.assertEqual(rows, [], [row.line() for row in rows])

        run(channel._handle_approve(event(
            f"/approve revoke {REPO}#{PR}", author_id=ADMIN_ID, username="admin",
            is_bot=False, thread_id=TOPIC, message_id=951)))
        recorded = self.record(channel)
        self.assertIn((recorded.get("requests") or {}).get(HEAD, {}).get("state"),
                      ("waiting", "ready"))
        self.assertTrue(self.approve_button(self.cards(self.chat)[0]))
        self.assertEqual(len(self.inbox(self.chat)), 1)
        rows = [row for row in channel.owed_store().open_rows()
                if row.kind == "admin" and row.item == f"#{PR}"]
        self.assertEqual(len(rows), 1, [row.line() for row in rows])



class DismissReviveTests(QueueCase):
    @staticmethod
    def _report(channel, at):
        return channel.drift.make(
            "protected_path_unapproved", "refused push #1091", at=at,
            data={"repo": REPO, "number": PR, "head": HEAD,
                  "branch": "deepseek/fix", "subject": "Fix the gate",
                  "title": "Fix the gate", "author": "DeepSeek",
                  "files": [PROTECTED]})

    def test_a_replayed_report_keeps_dismissed_and_only_a_newer_one_revives_it(self):
        github = FakeGitHub()
        github.gate = gate_view(checks="pending")
        channel = self.channel(github=github)
        # Production clock split: the channel's uptime clock is monotonic (small), while drift
        # rows and the shared request timestamps are wall time.
        channel._clock = lambda: 1234.0
        wall = float(time.time())
        run(channel._approval_check_pr(REPO, PR, now=wall))
        req = ac.Request(repo=REPO, head=HEAD, number=PR, files=(PROTECTED,))
        run(channel._dismiss_card(req.key, presser=str(ADMIN_ID)))
        recorded = self.record(channel)
        entry = (recorded.get("requests") or {}).get(HEAD, {})
        self.assertEqual(entry.get("state"), "dismissed")
        dismissed_at = float(entry.get("dismissed_at") or 0.0)
        self.assertGreater(dismissed_at, 1_000_000_000.0,
                           "dismissed_at must be wall time, not the monotonic uptime clock")
        self.assertFalse(self.approve_button(self.cards(self.chat)[0]))

        # A restart moves the monotonic clock back near zero; a replayed older report must
        # not revive the dismissed head.
        channel._clock = lambda: 5.0
        channel.drift.rows.append(self._report(channel, dismissed_at - 5.0))
        self.tick(channel, wall)
        recorded = self.record(channel)
        self.assertEqual((recorded.get("requests") or {}).get(HEAD, {}).get("state"),
                         "dismissed")
        self.assertFalse(self.approve_button(self.cards(self.chat)[0]))

        # A genuinely newer report (wall time after the dismissal) revives it.
        channel.drift.rows.append(self._report(channel, dismissed_at + 5.0))
        self.tick(channel, wall + 10.0)
        recorded = self.record(channel)
        self.assertEqual((recorded.get("requests") or {}).get(HEAD, {}).get("state"),
                         "waiting")
        self.assertTrue(self.approve_button(self.cards(self.chat)[0]))
        self.assertEqual(len(self.inbox(self.chat)), 1)

    def test_a_newer_report_during_a_github_outage_revives_to_waiting(self):
        github = FakeGitHub()
        github.gate = gate_view(checks="pending")
        channel = self.channel(github=github)
        channel._clock = lambda: 1234.0
        wall = float(time.time())
        run(channel._approval_check_pr(REPO, PR, now=wall))
        req = ac.Request(repo=REPO, head=HEAD, number=PR, files=(PROTECTED,))
        run(channel._dismiss_card(req.key, presser=str(ADMIN_ID)))
        dismissed_at = float(
            ((self.record(channel).get("requests") or {}).get(HEAD) or {}).get(
                "dismissed_at") or 0.0)
        github.fail_reads = True
        run(channel._approval_shared_check_pr(
            REPO, PR, now=wall + 10.0, revive_at=dismissed_at + 5.0,
            fallback_request=req))
        recorded = self.record(channel)
        entry = (recorded.get("requests") or {}).get(HEAD, {})
        self.assertEqual(entry.get("state"), "waiting")
        self.assertEqual(entry.get("dismissed_at"), 0.0)
        self.assertTrue(self.approve_button(self.cards(self.chat)[0]))


class OwedClockTests(QueueCase):
    def test_owed_row_is_wall_time_and_survives_the_monotonic_channel_clock(self):
        github = FakeGitHub()
        github.gate = gate_view(checks="pending")
        channel = self.channel(github=github)
        channel._clock = lambda: 1234.0           # monotonic uptime clock in production
        run(channel._approval_check_pr(REPO, PR, now=float(time.time())))
        rows = [row for row in channel.owed_store().open_rows()
                if row.kind == "admin" and row.item == f"#{PR}"]
        self.assertEqual(len(rows), 1, [row.line() for row in rows])
        self.assertGreater(float(rows[0].created_at), 1_000_000_000.0)
        self.assertGreater(float(rows[0].updated_at), 1_000_000_000.0)
        # The coordinator's stale sweep runs on wall time; the row must not expire.
        channel.owed_settle_stale()
        rows = [row for row in channel.owed_store().open_rows()
                if row.kind == "admin" and row.item == f"#{PR}"]
        self.assertEqual(len(rows), 1, [row.line() for row in rows])
        self.assertEqual(rows[0].closed_by, "")


class FollowUpTests(QueueCase):
    """#1114: real card age in /approve list, one GitHub read per PR per beat, no idle writes."""

    def _report(self, channel, head, at):
        return channel.drift.make(
            "protected_path_unapproved", "refused push #1114", at=at,
            data={"repo": REPO, "number": PR, "head": head,
                  "branch": "deepseek/fix", "subject": "Fix the gate",
                  "title": "Fix the gate", "author": "DeepSeek",
                  "files": [PROTECTED]})

    def test_approve_list_shows_the_real_card_age_on_the_monotonic_clock(self):
        github = FakeGitHub()
        github.gate = gate_view(checks="pending")
        channel = self.channel(github=github)
        channel._clock = lambda: 1234.0           # monotonic uptime clock in production
        wall = float(time.time())
        run(channel._approval_check_pr(REPO, PR, now=wall))
        channel._wall = lambda: wall + 30.0
        lines = channel._approval_waiting_lines(now=channel._clock(), states={})
        self.assertEqual(len(lines), 1, lines)
        self.assertIn("30s old", lines[0])
        reply = run(channel._handle_approve(event(
            "/approve list", author_id=ADMIN_ID, username="admin", is_bot=False,
            thread_id=TOPIC, message_id=12)))
        self.assertIn("30s old", reply)

    def test_one_beat_reads_github_once_for_a_pr_checked_by_a_report_and_the_tick(self):
        github = FakeGitHub()
        github.gate = gate_view(checks="pending")
        channel = self.channel(github=github)
        run(channel._approval_check_pr(REPO, PR, now=1000.0))
        github.calls.clear()
        github.gate = gate_view(head=HEAD2, checks="pending")
        channel.drift.rows.append(self._report(channel, HEAD2, 1010.0))
        self.tick(channel, 1010.0)
        self.assertEqual(len(github.calls), 1, github.calls)
        self.assertEqual(self.record(channel).get("head"), HEAD2)
        self.assertEqual(len(self.cards(self.chat)), 1, self.chat.messages)

        # The cache lives only for that beat: the next one sees check results turn green.
        github.calls.clear()
        review2 = f"Verdict: merge at {HEAD2[:7]}\n\n— Antigravity"
        qa2 = f"QA: pass at {HEAD2[:7]}\n— Reasonix"
        sec2 = f"Security: pass at {HEAD2[:7]}\n— Antigravity"
        github.gate = gate_view(head=HEAD2, comments=(review2, qa2, sec2),
                                checks="green")
        self.tick(channel, 1020.0)
        self.assertEqual(len(github.calls), 1, github.calls)
        self.assertEqual(self.record(channel).get("state"), "ready")

    def test_unchanged_beats_write_neither_the_request_nor_the_owed_row(self):
        from swarmly.telegram.owed import OwedStore
        github = FakeGitHub()
        github.gate = gate_view(checks="pending")
        channel = self.channel(github=github)
        run(channel._approval_check_pr(REPO, PR, now=1000.0))

        writes = []
        orig_write = channel.state_link.store.write

        async def counting_write(key, value, **kw):
            writes.append(key)
            return await orig_write(key, value, **kw)

        channel.state_link.store.write = counting_write
        owed_calls = []
        orig_save = OwedStore.save_all

        def counting_save(self, rows):
            owed_calls.append([row.id for row in rows])
            return orig_save(self, rows)

        with mock.patch.object(OwedStore, "save_all", counting_save):
            self.tick(channel, 1010.0)
            self.tick(channel, 1020.0)
        self.assertEqual(writes, [], writes)
        self.assertEqual(owed_calls, [], owed_calls)

        # A real change still saves both: the request becomes ready and the owed row updates.
        github.gate = gate_view(comments=(REVIEW, QA, SECURITY), checks="green")
        with mock.patch.object(OwedStore, "save_all", counting_save):
            self.tick(channel, 1100.0)
        self.assertIn(REQUEST_KEY, writes)
        self.assertTrue(owed_calls, "a changed owed row must be saved")
        self.assertEqual(self.record(channel).get("state"), "ready")

        # And a later idle beat again writes nothing.
        writes.clear()
        owed_calls.clear()
        with mock.patch.object(OwedStore, "save_all", counting_save):
            self.tick(channel, 1110.0)
        self.assertEqual(writes, [], writes)
        self.assertEqual(owed_calls, [], owed_calls)


if __name__ == "__main__":
    unittest.main()
