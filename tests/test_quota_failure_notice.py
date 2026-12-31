"""#900 item 3: a turn that fails on quota tells the topic's coordinator.

When a non-coordinator bot's turn fails on quota, the transport posts one notice in the topic
saying which bot failed, on which request, why, and when the freeze ends. The coordinator
decides whether to reassign, wait, or return the request to the sender; nothing is returned or
reassigned automatically, and the request stays named in the topic.
"""

from __future__ import annotations

import tempfile
import unittest

from swarmly.telegram.adapters import EchoAdapter
from swarmly.telegram.adapters.base import AdapterReply
from swarmly.telegram.quota import describe_until
from tests.swarm_group import Group, needs_swarm
from tests.test_telegram_channel import (ADMIN_ID, GROUP, event, make_channel, make_config,
                                         run)

QUOTA_ERROR = "Quota exceeded for this model. Please retry in 2h."
NOW = 1_800_000_000.0
TOPIC = 9400


class _Fail(EchoAdapter):
    """A runtime whose turn fails with *error* (quota by default)."""

    def __init__(self, alias="Hermes", error=QUOTA_ERROR):
        super().__init__(alias)
        self.error = error
        self.seen = []

    async def respond(self, message):
        self.seen.append(message.text or "")
        return AdapterReply(ok=False, text="", error=self.error)


def _topic_config():
    """Hermes, a developer in project topic 9400, with Claudebot as its coordinator."""
    return make_config(
        peers={"Claudebot": "@Claude_obot", "Codex": "CodexBot",
               "Antigravity": "AntigravityBot"},
        projects={"app": {"repo": "org/app", "topics": [TOPIC],
                          "members": {"Claudebot": {"roles": ["coordinator"]},
                                      "Hermes": {"roles": ["developer"]},
                                      "Codex": {"roles": ["developer"]}}}},
        adapter={"type": "echo"})


def _topic_channel(error=QUOTA_ERROR):
    adapter = _Fail(error=error)
    channel = make_channel(_topic_config(), adapter=adapter)
    channel._wall = lambda: NOW
    channel.topics.remember(GROUP, TOPIC, "Theme 3")
    return channel, adapter


def _request(channel, text="@HermesBot please review #109 at cf0b82a", *, message_id=155946,
             thread_id=TOPIC, author_id=ADMIN_ID, username="alice", is_bot=False):
    run(channel.handle_event(event(text, author_id=author_id, username=username,
                                   is_bot=is_bot, thread_id=thread_id,
                                   message_id=message_id)))


class TestQuotaFailureTellsTheCoordinator(unittest.TestCase):

    def test_the_notice_names_bot_request_why_and_freeze_end_in_the_topic(self):
        channel, adapter = _topic_channel()
        recorded = []
        original = channel.send

        async def record_send(text, **kwargs):
            if isinstance(text, str) and "failed on quota" in text:
                recorded.append((text, kwargs))
            return await original(text, **kwargs)

        channel.send = record_send
        # The observed case (#900): a peer's hand-off fails on the receiving bot's quota.
        _request(channel, author_id=202, username="Claude_obot", is_bot=True)

        self.assertTrue(channel._frozen)
        self.assertEqual(channel._freeze_ref, "quota")
        self.assertEqual(len(adapter.seen), 1)
        rows = channel._test_sender.sent
        notices = [r for r in rows if "failed on quota" in r["text"]]
        self.assertEqual(len(notices), 1, [r["text"] for r in rows])
        notice = notices[0]
        self.assertEqual(notice["reply_to"], 155946)
        text = notice["text"]
        self.assertTrue(text.startswith("⚙️ ❌ "), text)
        self.assertIn("@Claude_obot", text)
        self.assertIn("Hermes", text)
        self.assertIn("155946", text)
        self.assertIn("please review #109 at cf0b82a", text)
        self.assertIn(QUOTA_ERROR, text)
        self.assertIn("its provider's quota ran out", text)
        self.assertIn(describe_until(channel._freeze_until), text)
        self.assertIn("decides whether to reassign", text)
        self.assertIn("wait", text)
        self.assertIn("return it to the sender", text)
        self.assertIn("nothing was changed automatically", text)
        # Posted in the topic where the request was, and not suppressed by the freeze.
        self.assertEqual(len(recorded), 1)
        _notice, kwargs = recorded[0]
        self.assertEqual(kwargs.get("chat_id"), GROUP)
        self.assertEqual(kwargs.get("thread_id"), TOPIC)
        self.assertTrue(kwargs.get("allow_when_frozen"))

    def test_the_notice_is_actionable_for_the_coordinator_only(self):
        cases = (
            {"author_id": ADMIN_ID, "username": "alice", "is_bot": False},
            {"author_id": 202, "username": "CodexBot", "is_bot": True},
        )
        for sender in cases:
            with self.subTest(sender=sender["username"]):
                channel, _ = _topic_channel()
                _request(channel, **sender)
                notice = next(r["text"] for r in channel._test_sender.sent
                              if "failed on quota" in r["text"])
                coord_cfg = make_config(
                    agent={"name": "Claude_obot", "alias": "Claudebot", "bot_token": "1:T",
                           "home_channel_id": GROUP, "admin_user_id": ADMIN_ID},
                    peers={"Hermes": "HermesBot", "Codex": "CodexBot"})
                coordinator = make_channel(coord_cfg)
                decision, reason = coordinator.should_respond(event(
                    notice, author_id=901, username="HermesBot", is_bot=True, thread_id=TOPIC,
                    message_id=156000))
                self.assertTrue(decision, reason)
                peer_cfg = make_config(
                    agent={"name": "CodexBot", "alias": "Codex", "bot_token": "2:T",
                           "home_channel_id": GROUP, "admin_user_id": ADMIN_ID},
                    peers={"Claudebot": "@Claude_obot", "Hermes": "HermesBot"})
                peer = make_channel(peer_cfg)
                decision, reason = peer.should_respond(event(
                    notice, author_id=901, username="HermesBot", is_bot=True, thread_id=TOPIC,
                    message_id=156000))
                self.assertFalse(decision, reason)
                if sender["is_bot"]:
                    # The peer sender is named in the notice but never pinged.
                    self.assertIn("CodexBot", notice)
                    self.assertNotIn("@CodexBot", notice)

    def test_nothing_is_returned_or_reassigned_automatically(self):
        channel, _ = _topic_channel()
        _request(channel)
        sent = [r["text"] for r in channel._test_sender.sent]
        # Only the FROZEN broadcast and the coordinator notice: no message to another bot, no
        # automatic hand-off queue, and the request is not dropped from the topic.
        self.assertEqual(len(sent), 2, sent)
        self.assertFalse(any("CodexBot" in t or "AntigravityBot" in t for t in sent), sent)
        self.assertFalse(any("queued and waiting" in t for t in sent), sent)
        self.assertEqual(channel._pending_handoffs, {})
        # The request stays named in the topic notice, not dropped.
        notice = next(t for t in sent if "failed on quota" in t)
        self.assertIn("message 155946", notice)
        self.assertIn("please review #109 at cf0b82a", notice)

    def test_with_no_coordinator_the_request_is_still_posted_not_dropped(self):
        adapter = _Fail()
        config = make_config(
            peers={"Codex": "CodexBot", "Antigravity": "AntigravityBot"},
            adapter={"type": "echo"})
        channel = make_channel(config, adapter=adapter)
        channel._wall = lambda: NOW
        _request(channel, text="@HermesBot please review #109", thread_id=None)
        self.assertTrue(channel._frozen)
        notices = [r for r in channel._test_sender.sent
                   if "failed on quota" in r["text"]]
        self.assertEqual(len(notices), 1, [r["text"] for r in channel._test_sender.sent])
        notice = notices[0]
        for needle in ("Hermes", "please review #109", QUOTA_ERROR,
                       describe_until(channel._freeze_until)):
            self.assertIn(needle, notice["text"])
        self.assertEqual(notice["reply_to"], 155946)

    def test_a_non_quota_failure_still_posts_the_error_and_does_not_notify(self):
        channel, _ = _topic_channel(error="boom: exit code 1")
        _request(channel)
        self.assertFalse(channel._frozen)
        sent = [r["text"] for r in channel._test_sender.sent]
        self.assertTrue(any("❌" in t and "boom" in t for t in sent), sent)
        self.assertFalse(any("failed on quota" in t for t in sent), sent)

    def test_a_quota_exception_tells_the_coordinator_too(self):
        class Raising(EchoAdapter):
            async def respond(self, message):
                raise RuntimeError(QUOTA_ERROR)

        adapter = Raising("Hermes")
        channel = make_channel(_topic_config(), adapter=adapter)
        channel._wall = lambda: NOW
        channel.topics.remember(GROUP, TOPIC, "Theme 3")
        _request(channel)
        self.assertTrue(channel._frozen)
        notices = [r["text"] for r in channel._test_sender.sent
                   if "failed on quota" in r["text"]]
        self.assertEqual(len(notices), 1, [r["text"] for r in channel._test_sender.sent])
        self.assertIn("please review #109 at cf0b82a", notices[0])
        self.assertIn(QUOTA_ERROR, notices[0])
        self.assertIn(describe_until(channel._freeze_until), notices[0])
        self.assertFalse(any("❌ internal error" in r["text"]
                             for r in channel._test_sender.sent))

    def test_an_empty_quota_failure_on_a_bots_message_tells_the_coordinator(self):
        class Empty(EchoAdapter):
            async def respond(self, message):
                return AdapterReply(ok=False, meta={"empty": True}, error=QUOTA_ERROR)

        adapter = Empty("Hermes")
        channel = make_channel(_topic_config(), adapter=adapter)
        channel._wall = lambda: NOW
        channel.topics.remember(GROUP, TOPIC, "Theme 3")
        _request(channel, author_id=202, username="Claude_obot", is_bot=True)
        self.assertTrue(channel._frozen)
        notices = [r["text"] for r in channel._test_sender.sent
                   if "failed on quota" in r["text"]]
        self.assertEqual(len(notices), 1, [r["text"] for r in channel._test_sender.sent])
        self.assertIn("please review #109 at cf0b82a", notices[0])
        self.assertIn("155946", notices[0])

    def test_the_quoted_request_does_not_wake_another_peer(self):
        channel, _ = _topic_channel()
        _request(channel, text="@HermesBot ask @CodexBot to review #109")
        notice = next(r["text"] for r in channel._test_sender.sent
                      if "failed on quota" in r["text"])
        self.assertIn("ask", notice)
        self.assertIn("review #109", notice)
        self.assertNotIn("@CodexBot", notice)          # defused in the quote, never a mention
        codex_cfg = make_config(
            agent={"name": "CodexBot", "alias": "Codex", "bot_token": "2:T",
                   "home_channel_id": GROUP, "admin_user_id": ADMIN_ID},
            peers={"Claudebot": "@Claude_obot", "Hermes": "HermesBot"})
        decision, reason = make_channel(codex_cfg).should_respond(event(
            notice, author_id=901, username="HermesBot", is_bot=True, thread_id=TOPIC,
            message_id=156001))
        self.assertFalse(decision, reason)

    def test_a_single_rate_limit_blip_does_not_notify_the_coordinator(self):
        channel, _ = _topic_channel(error="429 Too Many Requests")
        _request(channel)
        self.assertFalse(channel._frozen)
        sent = [r["text"] for r in channel._test_sender.sent]
        self.assertTrue(any("429 Too Many Requests" in t for t in sent), sent)
        self.assertFalse(any("failed on quota" in t for t in sent), sent)


@needs_swarm
class TestQuotaFailureNoticeInTheSwarm(unittest.TestCase):
    """The multi-bot drill: the coordinator is told in the topic and makes the call."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.group = Group(tmp.name)
        self.addCleanup(self.group.close)
        for alias, role in (("Claudebot", "coordinator"), ("DeepSeek", "developer"),
                            ("Antigravity", "qa-tester")):
            self.group.join(alias, role)
            self.group.get(alias).channel.membership.state.coordinator = "Claudebot"
        self.group.tick()

    def test_the_coordinator_is_told_in_the_topic_and_decides(self):
        group = self.group
        deepseek = group.get("DeepSeek")
        coordinator = group.get("Claudebot")
        standby = group.get("Antigravity")
        calls = []

        async def quota_fail(_incoming, failed_event):
            calls.append(failed_event)
            return AdapterReply(ok=False, text="", error=QUOTA_ERROR)

        deepseek.channel._respond = quota_fail
        coordinator.adapter.on(
            "failed on quota", "Waiting for DeepSeek; nothing is reassigned.")
        group.say("Claudebot", "@DeepSeek_dd_bot please review #109 at cf0b82a")
        request_id = group.log[-1]["id"]
        group.pump()

        self.assertEqual(len(calls), 1)
        self.assertTrue(deepseek.channel._frozen)
        self.assertEqual(deepseek.channel._freeze_ref, "quota")
        notices = [row for row in group.log
                   if row["author"] == "DeepSeek" and "failed on quota" in row["text"]]
        self.assertEqual(len(notices), 1, [row["text"] for row in group.log])
        for needle in ("@Claude_obot", "DeepSeek", str(request_id),
                       "please review #109 at cf0b82a", QUOTA_ERROR,
                       describe_until(deepseek.channel._freeze_until),
                       "decides whether to reassign"):
            self.assertIn(needle, notices[0]["text"])
        # The coordinator was told in the topic: it ran a turn on the notice and decided.
        self.assertTrue(any("failed on quota" in prompt
                            for prompt in coordinator.adapter.turns),
                        coordinator.adapter.turns)
        self.assertTrue(any("nothing is reassigned" in text
                            for text in coordinator.sent))
        # Nothing was reassigned or returned automatically.
        self.assertEqual(standby.adapter.turns, [])
        self.assertFalse(any("queued and waiting" in row["text"] for row in group.log))
        self.assertEqual(len(deepseek.channel._paused_queue), 0)


if __name__ == "__main__":
    unittest.main()
