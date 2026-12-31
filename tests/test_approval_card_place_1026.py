"""#1026: approval cards go to the PR's linked work topic, never Swarm pulse.

Replays the #1023/#1024 case: a heart-beat in Swarm pulse names an open PR with a new head.
The transport must post the protected-path approval card in the PR's linked work topic (with
its Admin inbox link), never in Swarm pulse; approving a card (wherever it was posted) must
start exactly one merge turn in the PR's work topic; and when no merge turn can start, the
approval is still recorded and the card tells the admin what is missing.
"""

from __future__ import annotations

import asyncio
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import mock

from swarmly.telegram import approval_card as ac
from swarmly.telegram import control_press as cp
from swarmly.telegram.channel import PULSE_TOPIC_NAME
from tests.aio import run
from tests.test_control_center import FakeBot
from tests.test_telegram_channel import ADMIN_ID, GROUP, make_channel, make_config

REPO = "eeftychiou/swarmly"
PR = 1023
TOPIC = 307
PULSE = 5555
INBOX = 999
HEAD = "ea6f591" + "a" * 33
NEW = "720fbc2" + "b" * 33
PROTECTED = "swarmly/telegram/roles/qa-tester.md"


def request(head=HEAD):
    return ac.Request(
        repo=REPO, head=head, branch="deepseek/1023-approve",
        subject="One tap approve", number=PR, title="One tap approve", author="Reasonix",
        files=(PROTECTED,), asked_by="DeepSeek")


class PlaceCase(unittest.TestCase):
    def channel(self, tmp, *, linked=True, inbox=False):
        config = make_config(
            agent={"alias": "Reasonix", "name": "ReasonixBot", "role": "coordinator"},
            control={"chat_id": GROUP, "topic_id": TOPIC},
            github={"login": "bot", "poll_minutes": 5},
            projects={"swarmly": {
                "repo": REPO, "topics": [TOPIC], "cwd": tmp,
                "members": {"Reasonix": {"roles": ["coordinator"]},
                            "DeepSeek": {"roles": ["developer"]}}}},
            limits={"admin_inbox_topic_id": INBOX} if inbox else {})
        config.source_path = Path(tmp) / "config.yaml"
        config.state.dir = tmp
        channel = make_channel(config)
        channel.bot = FakeBot(shared_pin=True)
        channel.control_round = lambda: None
        channel.is_coordinator = lambda *args, **kwargs: True
        channel.topics.remember(GROUP, PULSE, PULSE_TOPIC_NAME, current=True)
        channel.state_link.topic_for_refs = (
            (lambda refs, repo=None, **kw: (GROUP, TOPIC)
             if any(str(PR) in str(ref) for ref in refs) else None)
            if linked else (lambda refs, repo=None, **kw: None))
        channel._views = {HEAD: self.view(HEAD), NEW: self.view(NEW)}
        channel._gh_client = SimpleNamespace(
            pr_view=lambda repo, number: dict(channel._views[HEAD]))
        channel._turns = []

        async def record_turn(text, chat_id, thread_id, **kw):
            channel._turns.append((text, chat_id, thread_id))
            return SimpleNamespace(ok=True, text="")

        channel.run_transport_turn = record_turn
        return channel

    @staticmethod
    def view(head=HEAD):
        return {"number": PR, "title": "One tap approve", "author": {"login": "Reasonix"},
                "state": "OPEN", "headRefOid": head,
                "headRefName": "deepseek/1023-approve",
                "files": [{"path": PROTECTED}], "mergeable": "MERGEABLE",
                "url": f"https://github.com/{REPO}/pull/{PR}"}

    def heartbeat(self, channel, text=None, head=HEAD):
        text = text or f"Open PR: {REPO}#{PR} needs approval ({head[:7]})"
        channel._views[HEAD] = self.view(head)
        channel._gh_client = SimpleNamespace(
            pr_view=lambda repo, number: dict(channel._views[HEAD]))

        async def go():
            await channel.send(text, chat_id=GROUP, thread_id=PULSE, notice=True)
            pending = [t for t in list(channel._self_tasks) if not t.done()]
            if pending:
                await asyncio.gather(*pending)

        run(go())

    def approve(self, channel, req, *, at=None):
        at = float(channel._clock()) if at is None else float(at)
        asked = {}
        reply = run(channel.handle_control_press(
            cp.Press(user_id=ADMIN_ID, data=ac.callback_data(req), at=at),
            observed=asked))
        run(channel._approvals_tick(now=at + ac.UNDO_SECONDS + 1.0))

        async def drain():
            pending = [t for t in list(channel._self_tasks) if not t.done()]
            if pending:
                await asyncio.gather(*pending)

        run(drain())
        return reply, asked

    def sent_cards(self, channel):
        return [row for row in channel.bot.sent
                if str(row.get("text", "")).startswith(("⚙️ 🔑 Approval needed", "🔐 Approval needed"))]


class HeartbeatPlacementTests(PlaceCase):
    def test_1023_heartbeat_in_swarm_pulse_posts_card_in_linked_topic_and_approval_wakes_there(self):
        with TemporaryDirectory() as tmp:
            channel = self.channel(tmp, linked=True, inbox=True)
            self.heartbeat(channel)

            cards = self.sent_cards(channel)
            self.assertEqual(len(cards), 1, channel.bot.sent)
            self.assertEqual(cards[0]["chat_id"], GROUP)
            self.assertEqual(cards[0]["message_thread_id"], TOPIC)
            self.assertFalse(any(row.get("message_thread_id") == PULSE
                                 and "Approval" in str(row.get("text", ""))
                                 for row in channel.bot.sent), channel.bot.sent)
            card = channel._approval_cards[request().key]
            self.assertEqual((card.chat_id, card.thread_id), (GROUP, TOPIC))
            inbox = [row for row in channel.bot.sent
                     if row.get("message_thread_id") == INBOX
                     and f"{REPO} #{PR}" in str(row.get("text", ""))]
            self.assertTrue(inbox, channel.bot.sent)
            self.assertIn(f"/{TOPIC}/", inbox[0]["text"])

            reply, asked = self.approve(channel, request())
            self.assertEqual(asked.get("verdict"), cp.RUN, reply)
            self.assertIn(f"{REPO}#{PR}", channel._approvals)
            self.assertEqual(len(channel._turns), 1, channel._turns)
            text, chat_id, thread_id = channel._turns[0]
            self.assertEqual((chat_id, thread_id), (GROUP, TOPIC))
            self.assertIn(f"{REPO}#{PR}", text)
            self.assertIn(HEAD, text)
            self.assertIn("merge gate", text)

    def test_each_new_head_goes_to_the_linked_topic_and_only_one_card_is_live(self):
        with TemporaryDirectory() as tmp:
            channel = self.channel(tmp, linked=True)
            self.heartbeat(channel)
            first = channel._approval_cards[request(HEAD).key]
            self.assertEqual((first.chat_id, first.thread_id), (GROUP, TOPIC))

            channel._test_clock["t"] += 60
            self.heartbeat(channel, head=NEW)
            cards = self.sent_cards(channel)
            self.assertEqual(len(cards), 2, channel.bot.sent)
            self.assertTrue(all(row.get("message_thread_id") == TOPIC for row in cards))
            second = channel._approval_cards[request(NEW).key]
            self.assertEqual((second.chat_id, second.thread_id), (GROUP, TOPIC))
            self.assertTrue(first.stale)
            live = [card for card in channel._approval_cards.values()
                    if card.request.number == PR and not card.stale
                    and not card.dismissed and not card.extra.get("approved_at")]
            self.assertEqual([card.request.head for card in live], [NEW])

    def test_pulse_heartbeat_without_a_linked_topic_uses_the_fallback_not_pulse(self):
        with TemporaryDirectory() as tmp:
            channel = self.channel(tmp, linked=False, inbox=True)
            self.heartbeat(channel)
            cards = self.sent_cards(channel)
            self.assertEqual(len(cards), 1, channel.bot.sent)
            self.assertEqual(cards[0]["message_thread_id"], TOPIC)
            self.assertNotEqual(cards[0]["message_thread_id"], PULSE)
            card = channel._approval_cards[request().key]
            self.assertEqual((card.chat_id, card.thread_id), (GROUP, TOPIC))
            self.assertTrue(any(row.get("message_thread_id") == INBOX
                                for row in channel.bot.sent), channel.bot.sent)

    def test_ordinary_topic_watch_still_posts_there_and_keeps_the_ci_watch(self):
        with TemporaryDirectory() as tmp:
            channel = self.channel(tmp, linked=False)
            with mock.patch("swarmly.github.watch.register_ci_watch") as watch:
                async def announce():
                    await channel.send(f"Opened {REPO}#{PR}",
                                       chat_id=GROUP, thread_id=TOPIC)
                    pending = [t for t in list(channel._self_tasks) if not t.done()]
                    if pending:
                        await asyncio.gather(*pending)
                run(announce())
            self.assertEqual(watch.call_count, 1, watch.call_args)
            self.assertEqual(watch.call_args[0][1:5], (REPO, PR, GROUP, TOPIC))
            cards = self.sent_cards(channel)
            self.assertEqual(len(cards), 1, channel.bot.sent)
            self.assertEqual(cards[0]["message_thread_id"], TOPIC)


class LegacyAndNoTopicWakeTests(PlaceCase):
    def legacy_pulse_card(self, channel, head=HEAD):
        req = request(head)
        card = ac.Card(request=req, chat_id=GROUP, thread_id=PULSE, message_id=777,
                       posted_at=float(channel._clock()))
        channel._approval_cards[req.key] = card
        channel.bot.sent.append({"chat_id": GROUP, "message_thread_id": PULSE,
                                 "message_id": 777, "text": "Legacy card",
                                 "reply_markup": {}})
        return req

    def test_a_live_pulse_card_at_upgrade_still_starts_the_merge_turn_in_the_linked_topic(self):
        with TemporaryDirectory() as tmp:
            channel = self.channel(tmp, linked=True)
            req = self.legacy_pulse_card(channel)

            reply, asked = self.approve(channel, req)

            self.assertEqual(asked.get("verdict"), cp.RUN, reply)
            self.assertIn(f"{REPO}#{PR}", channel._approvals)
            self.assertEqual(len(channel._turns), 1, channel._turns)
            text, chat_id, thread_id = channel._turns[0]
            self.assertEqual((chat_id, thread_id), (GROUP, TOPIC))
            self.assertIn(f"{REPO}#{PR}", text)
            self.assertIn(HEAD, text)

    def test_no_linked_work_topic_still_records_and_says_on_the_card_why(self):
        with TemporaryDirectory() as tmp:
            channel = self.channel(tmp, linked=False)
            req = self.legacy_pulse_card(channel)

            reply, asked = self.approve(channel, req)

            self.assertEqual(asked.get("verdict"), cp.RUN, reply)
            self.assertIn(f"{REPO}#{PR}", channel._approvals)
            self.assertEqual(channel._turns, [])
            shown = [edit["text"] for edit in channel.bot.edits
                     if edit.get("message_id") == 777]
            self.assertTrue(shown, channel.bot.edits)
            self.assertIn("No merge turn was started", shown[-1])
            self.assertIn("not linked to a work topic", shown[-1])
            self.assertIn(f"{REPO}#{PR}", shown[-1])


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
