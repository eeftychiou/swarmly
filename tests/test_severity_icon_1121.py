"""Acceptance tests for #1121: severity icons ignore titles, quotes and reasons.

Fails on the parent commit (f49219e): ``classify`` searched the entire message
including issue titles, topic names, quoted text and reasons, so approval
requests and placement lines were misclassified as error or info.
"""

from __future__ import annotations

import unittest

from swarmly.telegram import topic_cards as cards_mod
from swarmly.telegram.speaker import (
    DECISION,
    ERROR,
    INFO,
    classify,
    decorate,
)
from tests.aio import run
from tests.test_telegram_channel import GROUP, make_channel


class SeverityClassificationTests(unittest.TestCase):
    """Acceptance criteria for #1121."""

    def test_approval_requests_are_decisions_even_with_failure_words_in_title(self):
        self.assertEqual(
            classify('swarmly #1: approve new issue "Links are refused"'),
            DECISION,
        )
        self.assertEqual(
            classify('swarmly #2: approve new issue "Add a dark theme"'),
            DECISION,
        )
        self.assertEqual(
            classify('swarmly owner/repo #10: approve protected-path push "Fix failed auth" (abc1234)'),
            DECISION,
        )

    def test_placement_line_with_failure_words_in_title_or_reason_is_info(self):
        cases = [
            '#1116 is now worked in «Fix refused login», because the first attempt failed.',
            '#1116 is now worked in «Dark theme», because earlier work was refused.',
            'swarmly #1116 is now worked in «Links are failed», because it was not found.',
            '#42 moved here — "refused" in the title. Reason: failed check in the old topic.',
        ]
        for line in cases:
            with self.subTest(line=line):
                self.assertEqual(classify(line), INFO)

    def test_explicit_severity_overrides_word_guessing(self):
        self.assertEqual(
            classify('Something failed in "Title"', severity=INFO),
            INFO,
        )
        self.assertEqual(
            classify('swarmly #1: approve new issue "Links are refused"', severity=DECISION),
            DECISION,
        )

    def test_real_refusal_still_gets_error_and_names_handler(self):
        cases = [
            "⚠️ #42 not started: home has not placed it in this topic.",
            "⚠️ WAKE refused: a reply may carry at most 3 of them",
            "Refused: #42 is not approved by the admin.",
            "⛔ Not delivered to Claudebot: out of quota.",
        ]
        for text in cases:
            with self.subTest(text=text):
                self.assertEqual(classify(text), ERROR)
                decorated = decorate(text, handler="Claudebot")
                self.assertTrue(decorated.startswith("⚙️ ❌ "), decorated)
                self.assertRegex(
                    decorated,
                    r"(?i)\b(?:handled by|dealt with by|admin|home|coordinator)\b",
                )


class ChannelSeveritySendingTests(unittest.TestCase):
    """Channel and Admin inbox sending paths state their severity (#1121)."""

    def test_admin_inbox_approval_link_gets_decision_icon(self):
        channel = make_channel()
        sent_messages = []

        class FakeBot:
            async def send_message(self, **kwargs):
                sent_messages.append(kwargs)
                return type("Msg", (), {"message_id": 901})()

        channel.bot = FakeBot()
        channel._admin_inbox_topic = lambda: 777
        card = cards_mod.Card(
            id="card-1121",
            kind=cards_mod.APPROVAL,
            chat_id=GROUP,
            thread_id=101,
            message_id=55,
            title="New items",
            project="swarmly",
            items=['#1 Links, approvals and reviewer assignments are refused (issue)'],
            created_at=1.0,
            text="Approval needed",
        )
        run(channel._sync_card_inbox_link(card))
        self.assertTrue(sent_messages)
        self.assertIn("⚙️ 🔑 ", sent_messages[-1]["text"])

    def test_placement_notice_gets_info_icon(self):
        channel = make_channel()
        run(channel._send_message_notice(
            '#1116 is now worked in «Fix refused login», because the first attempt failed.',
            None,
            chat_id=GROUP,
            thread_id=101,
            severity="info",
        ))
        got = channel._test_sender.sent[-1]["text"]
        self.assertTrue(got.startswith("⚙️ ℹ️ "), got)
