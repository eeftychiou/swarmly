"""Non-members ignore a project, in the transport (design §6.4, #640).

A bot outside a project's `members` takes no turn in its topics, whoever wrote the message —
a peer bot, the project's coordinator, an `ASSIGN:` line or a reply. The admin naming it gets
one transport line (no model) at most once per topic per hour; an empty member list means
nobody (#824/P3), not every bot.
"""

from __future__ import annotations

import dataclasses
import unittest

from swarmly.telegram.routing import Facts, Message, decide
from tests.aio import run
from tests.test_registry_routing import PEERS, TOPIC, admin
from tests.test_telegram_channel import ADMIN_ID, event, make_channel, make_config
from tests.test_transport_enforcement import Recording

MEMBERS = {"Claudebot": {"roles": ["coordinator"]},
           "Codex": {"roles": ["developer"]}}


def facts_for_hermes(coordinator="claudebot", linked=("claudebot", "claude_obot",
                                                      "hermesbot")):
    return Facts(me="hermes", coordinator=coordinator, linked=frozenset(linked),
                 coordinator_handle="claude_obot", me_handle="hermesbot")


_LIVE = object()                  # facts=None means "the lease has no live holder"


def channel_for(*, members=MEMBERS, facts=_LIVE):
    projects = {} if members is None else {"app": {"repo": "org/app", "topics": [TOPIC],
                                                   "members": members}}
    config = make_config(peers=PEERS, projects=projects)
    adapter = Recording("on it")
    channel = make_channel(config, adapter=adapter)
    channel.state_link.route_facts = (
        lambda chat, thread: (facts_for_hermes() if facts is _LIVE else facts)
        if thread == TOPIC else None)
    channel.state_link.note_admin_mentions = lambda *a, **kw: None
    channel._topic_adapter = lambda workdir, suffix: adapter    # count turns, not replies
    return channel, adapter


def peer(text, handle="CodexBot"):
    return event(text, username=handle, is_bot=True, thread_id=TOPIC)


class DecideMembershipTests(unittest.TestCase):
    def test_a_non_member_is_ignored_whatever_the_message(self):
        # The routing table cannot express this rule without the field; assert it first so a
        # head that lacks it fails as an assertion, not as a constructor error.
        self.assertIn("members", {f.name for f in dataclasses.fields(Facts)})
        facts = Facts(me="hermes", coordinator="claudebot",
                      linked=frozenset({"claudebot", "hermesbot"}),
                      me_handle="hermesbot", members=frozenset({"claudebot", "codex"}),
                      project="app")
        self.assertFalse(facts.i_am_member)
        for message in (
            Message(author="codex", author_is_bot=True, author_is_admin=False,
                    names_me=True, replies_to_me=False, handed_to_me=False),
            Message(author=None, author_is_bot=False, author_is_admin=True,
                    names_me=True, replies_to_me=False, handed_to_me=True),
            Message(author="claudebot", author_is_bot=True, author_is_admin=False,
                    names_me=True, replies_to_me=True, handed_to_me=True),
        ):
            route = decide(facts, message)
            self.assertFalse(route.respond)
            self.assertEqual(route.nonmember, "app")
            self.assertFalse(route.refuse_unlinked)

    def test_a_member_still_routes_and_no_members_means_no_gate(self):
        self.assertIn("members", {f.name for f in dataclasses.fields(Facts)})
        member = Facts(me="codex", coordinator="claudebot",
                       linked=frozenset({"claudebot", "codexbot"}),
                       me_handle="codexbot", members=frozenset({"claudebot", "codex"}),
                       project="app")
        self.assertTrue(member.i_am_member)
        self.assertTrue(decide(member, Message(author=None, author_is_bot=False,
                                               author_is_admin=True, names_me=True,
                                               replies_to_me=False,
                                               handed_to_me=False)).respond)
        legacy = Facts(me="hermes", coordinator="claudebot",
                       linked=frozenset({"claudebot", "hermesbot"}),
                       me_handle="hermesbot")
        self.assertTrue(legacy.i_am_member)
        self.assertTrue(decide(legacy, Message(author=None, author_is_bot=False,
                                               author_is_admin=True, names_me=True,
                                               replies_to_me=False,
                                               handed_to_me=False)).respond)


class MembershipWithoutALiveLease(unittest.TestCase):
    """#668: the membership gate cannot depend on the registry having facts.

    ``route_facts()`` is None while the project's lease has no live holder -- before the first
    claim, between a yield and the reclaim, and while auto-paused -- and the mention rules used
    to run a non-member's turn in exactly that window.
    """

    def test_a_non_member_mention_gets_no_turn_with_or_without_a_live_lease(self):
        for facts in (None, facts_for_hermes()):
            with self.subTest(live_lease=facts is not None):
                channel, adapter = channel_for(facts=facts)
                run(channel.handle_event(peer("@HermesBot take this over")))
                self.assertEqual(adapter.prompts, [])

    def test_the_admin_naming_a_non_member_gets_no_turn_either(self):
        for facts in (None, facts_for_hermes()):
            with self.subTest(live_lease=facts is not None):
                channel, adapter = channel_for(facts=facts)
                run(channel.handle_event(admin("@HermesBot what is left?")))
                self.assertEqual(adapter.prompts, [])
                # The admin still gets the one transport line, without a model turn.
                self.assertIn("not assigned to project app", channel._test_sender.last)

    def test_an_assign_to_a_non_member_gets_no_turn_without_a_live_lease(self):
        channel, adapter = channel_for(facts=None)
        run(channel.handle_event(event("ASSIGN: @HermesBot fix the parser",
                                       author_id=ADMIN_ID, username="admin",
                                       is_bot=False, thread_id=TOPIC)))
        self.assertEqual(adapter.prompts, [])

    def test_a_members_mention_still_runs_without_a_live_lease(self):
        channel, adapter = channel_for(
            members={"Claudebot": {"roles": ["coordinator"]},
                     "Hermes": {"roles": ["developer"]}}, facts=None)
        run(channel.handle_event(admin("@HermesBot build it")))
        self.assertEqual(len(adapter.prompts), 1)          # positive control


class NonMemberChannelTests(unittest.TestCase):
    def test_a_peer_naming_a_non_member_gets_no_turn_and_no_reply(self):
        channel, adapter = channel_for()
        run(channel.handle_event(peer("@HermesBot take this over")))
        self.assertEqual(adapter.prompts, [])
        self.assertEqual(channel._test_sender.sent, [])

    def test_the_projects_coordinator_gets_no_turn_either(self):
        channel, adapter = channel_for()
        run(channel.handle_event(peer("@HermesBot review this", handle="Claude_obot")))
        self.assertEqual(adapter.prompts, [])
        self.assertEqual(channel._test_sender.sent, [])

    def test_an_assign_to_a_non_member_gets_no_turn(self):
        # The same ASSIGN drives a turn when the bot is a member: the difference below is
        # the membership gate, not the ASSIGN line failing to route at all.
        member, member_adapter = channel_for(
            members={"Claudebot": {"roles": ["coordinator"]},
                     "Hermes": {"roles": ["developer"]}})
        run(member.handle_event(event("ASSIGN: @HermesBot fix the parser",
                                      author_id=ADMIN_ID, username="admin",
                                      is_bot=False, thread_id=TOPIC)))
        self.assertEqual(len(member_adapter.prompts), 1)

        channel, adapter = channel_for()
        run(channel.handle_event(event("ASSIGN: @HermesBot fix the parser",
                                       author_id=ADMIN_ID, username="admin",
                                       is_bot=False, thread_id=TOPIC)))
        self.assertEqual(adapter.prompts, [])
        self.assertEqual(len(channel._test_sender.sent), 1)
        self.assertIn("not assigned to project app", channel._test_sender.last)

    def test_a_peer_request_to_a_non_member_gets_no_ack(self):
        from swarmly.telegram.wire import Envelope, MessageType, format_message
        request = format_message(Envelope(type=MessageType.REQUEST, to="Hermes", id="r1"),
                                 "@HermesBot do the thing")
        member, member_adapter = channel_for(
            members={"Claudebot": {"roles": ["coordinator"]},
                     "Hermes": {"roles": ["developer"]}})
        run(member.handle_event(peer(request)))
        self.assertEqual(len(member_adapter.prompts), 1)
        self.assertTrue(any(" ACK " in m["text"] for m in member._test_sender.sent),
                        member._test_sender.sent)

        channel, adapter = channel_for()
        run(channel.handle_event(peer(request)))
        self.assertEqual(adapter.prompts, [])
        self.assertEqual(channel._test_sender.sent, [])

    def test_a_reply_to_a_non_member_gets_no_turn(self):
        member, member_adapter = channel_for(
            members={"Claudebot": {"roles": ["coordinator"]},
                     "Hermes": {"roles": ["developer"]}})
        run(member.handle_event(event("yes, do that", author_id=ADMIN_ID,
                                      username="admin", is_bot=False, thread_id=TOPIC,
                                      replies_to_bot=True)))
        self.assertEqual(len(member_adapter.prompts), 1)

        channel, adapter = channel_for()
        run(channel.handle_event(event("yes, do that", author_id=ADMIN_ID,
                                       username="admin", is_bot=False, thread_id=TOPIC,
                                       replies_to_bot=True)))
        self.assertEqual(adapter.prompts, [])
        self.assertIn("not assigned to project app", channel._test_sender.last)

    def test_the_admin_gets_one_line_per_topic_per_hour(self):
        channel, adapter = channel_for()
        run(channel.handle_event(admin("@HermesBot what is left?")))
        self.assertEqual(adapter.prompts, [])
        self.assertEqual(len(channel._test_sender.sent), 1)
        line = channel._test_sender.last
        self.assertIn("not assigned to project app", line)
        self.assertIn("/project assign app", line)

        run(channel.handle_event(admin("@HermesBot and now?")))
        self.assertEqual(len(channel._test_sender.sent), 1)      # same hour, same topic

        channel._clock = lambda: 5000.0                          # past the hour
        run(channel.handle_event(admin("@HermesBot still there?")))
        self.assertEqual(len(channel._test_sender.sent), 2)

    def test_a_member_takes_its_turn(self):
        channel, adapter = channel_for(
            members={"Claudebot": {"roles": ["coordinator"]},
                     "Hermes": {"roles": ["developer"]}})
        run(channel.handle_event(admin("@HermesBot build it")))
        self.assertEqual(len(adapter.prompts), 1)

    def test_an_empty_member_list_means_nobody(self):
        channel, adapter = channel_for(members={})
        channel._clock = lambda: 1000.0
        run(channel.handle_event(admin("@HermesBot build it")))
        self.assertEqual(adapter.prompts, [])
        self.assertIn("has no agents", channel._test_sender.last)


if __name__ == "__main__":      # pragma: no cover
    unittest.main()
