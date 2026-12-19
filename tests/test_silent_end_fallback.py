"""A turn that owed an answer may not end in silence (#497).

Live, 31 Oct: a turn answered an assignment addressed to it with ``NO_REPLY`` and its topic
went quiet. Nothing was posted, so the sender could not tell a lost reply from a dead
transport without asking. An admin's message and an assignment that names this agent now get
a short fallback line instead; unaddressed peer traffic and the transport's own briefs keep
their silence, which is what the sentinel is for.
"""

import unittest

from swarmly.telegram.adapters import EchoAdapter
from swarmly.telegram.adapters.base import AdapterReply
from tests.aio import run
from tests.test_telegram_channel import ADMIN_ID, event, make_channel, make_config

BOUND = {"app": {"repo": "org/app", "topics": list(range(9400, 9414)),
                 "members": {"Hermes": {"roles": ["coordinator"]}}}}


def bound_channel(adapter=None):
    return make_channel(make_config(projects=BOUND), adapter=adapter)


class Silent(EchoAdapter):
    """A runtime that chose the sentinel: the transport never posts ``NO_REPLY``."""

    async def respond(self, message):
        return AdapterReply(text="NO_REPLY")


def posted(channel):
    return [entry["text"] for entry in channel._test_sender.sent]


class SilentEndTests(unittest.TestCase):
    def test_an_admin_question_never_ends_in_silence(self):
        channel = bound_channel(adapter=Silent("Hermes"))
        run(channel.handle_event(event(
            "@HermesBot please take #497", author_id=ADMIN_ID, username="admin",
            is_bot=False, replies_to_bot=True, thread_id=9400, message_id=71)))
        lines = posted(channel)
        self.assertEqual(len(lines), 1)
        self.assertIn("finished the turn without a reply", lines[0])

    def test_an_assignment_addressed_to_this_agent_never_ends_in_silence(self):
        channel = bound_channel(adapter=Silent("Hermes"))
        run(channel.handle_event(event(
            "@HermesBot please take #497.\nASSIGN: @HermesBot #497 as developer",
            author_id=404, username="CodexBot", is_bot=True,
            thread_id=9401, message_id=72)))
        lines = posted(channel)
        self.assertEqual(len(lines), 1)
        self.assertIn("finished the turn without a reply", lines[0])

    def test_the_transports_own_brief_may_still_end_in_silence(self):
        channel = bound_channel(adapter=Silent("Hermes"))
        brief = event("carry on from where you stopped", author_id=ADMIN_ID,
                      username="admin", is_bot=False, thread_id=9402, message_id=73)
        brief.self_task = True
        run(channel.handle_event(brief))
        self.assertEqual(posted(channel), [])

    def test_unaddressed_peer_traffic_posts_nothing(self):
        channel = bound_channel(adapter=Silent("Hermes"))
        run(channel.handle_event(event(
            "moving the deploy ticket forward", author_id=404, username="CodexBot",
            is_bot=True, thread_id=9403, message_id=74)))
        self.assertEqual(posted(channel), [])

    def test_a_peer_mention_without_an_assignment_may_end_in_silence(self):
        # Live, 8 Dec: "Thanks, noted", "Merged: #563" and report-backs named the bot, and
        # each silent turn drew a warning line: 25 in one round.
        channel = bound_channel(adapter=Silent("Hermes"))
        for n, text in enumerate(("@HermesBot: Thanks, noted.",
                                  "@HermesBot Merged: #563 at 7efd434.",
                                  "@HermesBot: Review posted on #555, signed.")):
            run(channel.handle_event(event(
                text, author_id=404, username="CodexBot", is_bot=True,
                thread_id=9405 + n, message_id=80 + n)))
        self.assertEqual(posted(channel), [])

    def test_an_assignment_to_another_bot_owes_this_one_nothing(self):
        channel = bound_channel(adapter=Silent("Hermes"))
        run(channel.handle_event(event(
            "@HermesBot FYI.\nASSIGN: @CodexBot #497 as reviewer", author_id=404,
            username="CodexBot", is_bot=True, thread_id=9410, message_id=90)))
        self.assertEqual(posted(channel), [])

    def machine_only(self, text):
        class MachineOnly(EchoAdapter):
            async def respond(self, message):
                return AdapterReply(text=text)
        return bound_channel(adapter=MachineOnly("Hermes"))

    def test_a_peer_assignment_answered_with_machine_lines_only_is_not_silence(self):
        channel = self.machine_only("MEMORY:\n- the round waits on CI for #497")
        run(channel.handle_event(event(
            "@HermesBot take #497\nASSIGN: @HermesBot #497 as developer", author_id=404,
            username="CodexBot", is_bot=True, thread_id=9411, message_id=91)))
        self.assertEqual(posted(channel), [])

    def test_a_person_is_still_told_when_only_machine_lines_came_back(self):
        channel = self.machine_only("MEMORY:\n- the round waits on CI for #497")
        run(channel.handle_event(event(
            "@HermesBot please take #497", author_id=ADMIN_ID, username="admin",
            is_bot=False, replies_to_bot=True, thread_id=9412, message_id=92)))
        self.assertIn("finished the turn without a reply", posted(channel)[0])

    def test_machine_lines_and_no_reply_are_still_silence(self):
        channel = self.machine_only("MEMORY:\n- a lesson\nNO_REPLY")
        run(channel.handle_event(event(
            "@HermesBot take #497\nASSIGN: @HermesBot #497 as developer", author_id=404,
            username="CodexBot", is_bot=True, thread_id=9413, message_id=93)))
        self.assertIn("finished the turn without a reply", posted(channel)[0])

    def test_a_real_answer_is_posted_once_and_not_padded(self):
        channel = bound_channel()                # EchoAdapter: a real line
        run(channel.handle_event(event(
            "@HermesBot please take #497", author_id=ADMIN_ID, username="admin",
            is_bot=False, replies_to_bot=True, thread_id=9404, message_id=75)))
        lines = posted(channel)
        self.assertEqual(len(lines), 1)
        self.assertNotIn("finished the turn without a reply", lines[0])


if __name__ == "__main__":
    unittest.main()
