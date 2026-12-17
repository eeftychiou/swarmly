"""A turn carries every role the bot holds in the topic's project (§6.1, #641).

General keeps ``agent.role``. A project topic uses the project's ``members`` roles instead --
all of them, not one -- and a role with no role file yet (``architect``,
``security-reviewer``, added in 5.9) names the role without breaking the turn.
"""

from __future__ import annotations

import unittest

from swarmly.telegram.adapters.base import turn_card
from tests.aio import run
from tests.test_telegram_channel import ADMIN_ID, event, make_channel, make_config
from tests.test_transport_enforcement import Recording

TOPIC = 9400


class RoleRecording(Recording):
    """Records the turn message's role brief as well as its text."""

    def __init__(self) -> None:
        super().__init__("on it")
        self.briefs = []
        self.cards = []

    async def respond(self, message):
        self.briefs.append(getattr(message, "role_brief", None))
        self.cards.append(turn_card(message))
        return await super().respond(message)


def channel_with(members, *, role="coordinator"):
    project = {"repo": "org/app", "topics": [TOPIC]}
    if members is not None:
        project["members"] = members
    overrides = {"projects": {"app": project}}
    if role:
        overrides["agent"] = {"role": role}
    adapter = RoleRecording()
    channel = make_channel(make_config(**overrides), adapter=adapter)
    channel._topic_adapter = lambda workdir, suffix: adapter
    return channel, adapter


def turn(channel, thread_id=TOPIC):
    return run(channel.handle_event(event(
        "@HermesBot build it", author_id=ADMIN_ID, username="admin", is_bot=False,
        thread_id=thread_id, message_id=11)))


class ProjectRoleBriefTests(unittest.TestCase):
    def test_a_project_turn_carries_every_role_the_bot_holds_there(self):
        members = {"Claudebot": {"roles": ["coordinator"]},
                   "Hermes": {"roles": ["developer", "reviewer"]}}
        channel, adapter = channel_with(members, role="coordinator")
        turn(channel)
        brief = adapter.briefs[0]
        self.assertIsNotNone(brief)
        self.assertTrue(brief.startswith("developer: "), brief)
        self.assertIn(" | reviewer: ", brief)
        self.assertNotIn("coordinator:", brief)      # the global role does not ride along
        self.assertIn("developer", adapter.cards[0])
        self.assertIn("reviewer", adapter.cards[0])
        # The whole combined brief reaches the model, not a 160-character cut of it.
        self.assertIn("fix-first verdict", adapter.cards[0])

    def test_a_single_project_role_wins_over_the_global_one(self):
        members = {"Claudebot": {"roles": ["coordinator"]},
                   "Hermes": {"roles": ["qa-tester"]}}
        channel, adapter = channel_with(members, role="coordinator")
        turn(channel)
        self.assertTrue(adapter.briefs[0].startswith("qa-tester: "), adapter.briefs[0])

    def test_a_role_without_a_role_file_is_named_not_fatal(self):
        members = {"Claudebot": {"roles": ["coordinator"]},
                   "Hermes": {"roles": ["architect", "developer"]}}
        channel, adapter = channel_with(members, role="coordinator")
        turn(channel)
        brief = adapter.briefs[0]
        self.assertIn("architect", brief)
        self.assertIn("developer: ", brief)

    def test_a_bot_with_no_global_role_still_carries_the_project_roles(self):
        members = {"Claudebot": {"roles": ["coordinator"]},
                   "Hermes": {"roles": ["developer"]}}
        channel, adapter = channel_with(members, role="")
        turn(channel)
        self.assertTrue(adapter.briefs[0].startswith("developer: "), adapter.briefs[0])

    def test_general_uses_agent_role(self):
        members = {"Claudebot": {"roles": ["coordinator"]},
                   "Hermes": {"roles": ["developer", "reviewer"]}}
        channel, adapter = channel_with(members, role="coordinator")
        turn(channel, thread_id=None)
        self.assertTrue(adapter.briefs[0].startswith("coordinator: "), adapter.briefs[0])

    def test_a_project_with_no_members_turns_nobody(self):
        channel, adapter = channel_with(None, role="coordinator")
        turn(channel)
        self.assertEqual(adapter.briefs, [])
        self.assertIn("has no agents", channel._test_sender.last)


if __name__ == "__main__":      # pragma: no cover
    unittest.main()
