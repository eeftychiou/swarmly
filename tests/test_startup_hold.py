"""#851: a human message that arrives while the shared store is loading is held, not dropped.

While the state store is starting, ``route_facts()`` returns ``None`` and an unaddressed
human message in a project/registry topic falls through to the mention rules as "not
addressed to this agent". It must be queued (bounded, visible notice on expiry/ceiling) and
replayed through the normal routing path once the store is ready -- re-checking sender and
roster at delivery time.
"""

from __future__ import annotations

import asyncio
import unittest
from types import SimpleNamespace

from swarmly.telegram.routing import Facts
from tests.test_telegram_channel import ADMIN_ID, event, make_channel, make_config, run
from tests.test_transport_enforcement import Recording

TOPIC = 9400


class ReadyLaterStore:
    """The shared store while ``StateLink._start`` is still loading it."""

    def __init__(self):
        self.ready = False
        self.log = SimpleNamespace(last_pos=0, base=None, ops=())

    def keys(self, prefix=""):
        return []

    def read(self, key):
        return None

    def state_hash(self):
        return "test-hash"

    def holds_lease(self):
        return False

    async def start(self):
        self.ready = True


COORD_FACTS = Facts(me="hermes", coordinator="hermes",
                    linked=frozenset({"hermes", "hermesbot"}),
                    coordinator_handle="hermesbot", me_handle="hermesbot")
OTHER_FACTS = Facts(me="hermes", coordinator="claudebot",
                    linked=frozenset({"claudebot", "claude_obot"}),
                    coordinator_handle="claude_obot", me_handle="hermesbot")


def startup_channel(*, coordinator=True, facts=None):
    agent = {"alias": "Hermes", "name": "HermesBot"}
    if coordinator:
        agent["role"] = "coordinator"
    config = make_config(
        agent=agent,
        state={"backend": "telegram"},
        projects={"app": {"repo": "org/app", "topics": [TOPIC],
                          "members": {"Hermes": {"roles": ["coordinator"]},
                                      "Claudebot": {"roles": ["coordinator"]}}}})
    adapter = Recording("on it")
    channel = make_channel(config, adapter=adapter)
    store = ReadyLaterStore()
    store.clock = channel._clock
    store.server_now = channel._clock
    channel.state_link.store = store
    # Presence/auto-pause is unrelated to this race; keep the project routeable.
    channel.project_auto_pause_reason = lambda key: ""
    channel.project_lease = lambda key: None
    current = {"facts": COORD_FACTS if facts is None else facts}

    def route_facts(chat, thread):
        return current["facts"] if (getattr(store, "ready", False)
                                    and thread == TOPIC) else None

    channel.state_link.route_facts = route_facts
    channel.state_link.note_admin_mentions = lambda *a, **k: None
    return channel, adapter, store, current


def human(text, *, message_id=101, thread_id=TOPIC, author_id=ADMIN_ID,
          username="admin"):
    return event(text, author_id=author_id, username=username, is_bot=False,
                 thread_id=thread_id, message_id=message_id)


async def settle(limit=100):
    for _ in range(limit):
        await asyncio.sleep(0)


class StartupHoldTests(unittest.TestCase):
    def test_a_human_message_before_state_ready_is_answered_after_it(self):
        channel, adapter, _store, _ = startup_channel()

        async def scenario():
            await channel.handle_event(human("what is left on the round?", message_id=101))
            self.assertEqual(adapter.prompts, [], "no turn while the store is loading")
            await channel.state_link._start()
            await settle()

        run(scenario())
        self.assertEqual(len(adapter.prompts), 1)
        self.assertIn("what is left on the round?", adapter.prompts[0])

    def test_a_redelivered_held_message_runs_only_one_turn(self):
        channel, adapter, _store, _ = startup_channel()
        ev = human("please handle this once", message_id=102)

        async def scenario():
            await channel.handle_event(ev)
            await channel.handle_event(ev)
            await channel.state_link._start()
            await settle()

        run(scenario())
        self.assertEqual(len(adapter.prompts), 1)

    def test_commands_are_not_delayed_while_the_store_loads(self):
        channel, adapter, _store, _ = startup_channel()

        async def scenario():
            reply = await channel.handle_event(
                event("/ping@HermesBot", author_id=ADMIN_ID, username="admin",
                      is_bot=False, thread_id=TOPIC, message_id=103))
            self.assertIsNotNone(reply, "the /ping is answered immediately")
            self.assertEqual(adapter.prompts, [])
            self.assertIn("pong", reply.lower())

        run(scenario())

    def test_an_expired_held_message_posts_a_visible_notice(self):
        channel, adapter, _store, _ = startup_channel()
        channel.STARTUP_HOLD_SECONDS = 0.0

        async def scenario():
            await channel.handle_event(human("please pick this up", message_id=104))
            await asyncio.sleep(0.2)
            await settle()

        run(scenario())
        texts = [sent["text"] for sent in channel._test_sender.sent]
        self.assertTrue(any("not ready" in t and "send it again" in t for t in texts), texts)
        self.assertEqual(adapter.prompts, [])

    def test_the_startup_queue_ceiling_reports_the_drop(self):
        channel, _adapter, _store, _ = startup_channel()
        channel.STARTUP_HOLD_MAX_PER_TOPIC = 1

        async def scenario():
            await channel.handle_event(human("first", message_id=105))
            await channel.handle_event(human("second", message_id=106))

        run(scenario())
        texts = [sent["text"] for sent in channel._test_sender.sent]
        self.assertTrue(any("could not be kept" in t and "send it again" in t
                            for t in texts), texts)

    def test_the_coordinator_posts_one_still_starting_notice_per_topic(self):
        channel, _adapter, _store, _ = startup_channel()
        channel.STARTUP_HOLD_NOTICE_SECONDS = 0.0

        async def scenario():
            await channel.handle_event(human("one", message_id=107))
            await channel.handle_event(human("two", message_id=108))
            await asyncio.sleep(0.2)

        run(scenario())
        lines = [sent["text"] for sent in channel._test_sender.sent
                 if "still starting" in sent["text"]]
        self.assertEqual(len(lines), 1, lines)
        self.assertIn("state is ready", lines[0])

    def test_the_roster_is_rechecked_at_delivery_not_arrival(self):
        channel, adapter, _store, current = startup_channel(
            coordinator=False, facts=OTHER_FACTS)

        async def scenario():
            await channel.handle_event(human("the admin asks for this", message_id=109))
            # The roster changed while the message was waiting: now this bot coordinates.
            current["facts"] = COORD_FACTS
            await channel.state_link._start()
            await settle()

        run(scenario())
        self.assertEqual(len(adapter.prompts), 1)

    def test_the_sender_is_rechecked_at_delivery(self):
        channel, adapter, _store, _ = startup_channel()

        async def scenario():
            await channel.handle_event(human("take this", message_id=110))
            # The sender is no longer the admin (or a member) before the store is ready.
            channel.config.identity.admin_user_id = 42
            await channel.state_link._start()
            await settle()

        run(scenario())
        self.assertEqual(adapter.prompts, [])

    def test_held_messages_replay_oldest_first(self):
        channel, adapter, _store, _ = startup_channel()

        async def scenario():
            await channel.handle_event(human("first-held", message_id=111))
            await channel.handle_event(human("second-held", message_id=112))
            await channel.state_link._start()
            await settle()

        run(scenario())
        self.assertEqual(len(adapter.prompts), 2, adapter.prompts)
        self.assertIn("first-held", adapter.prompts[0])
        self.assertIn("second-held", adapter.prompts[1])

    def test_an_addressed_message_on_a_non_coordinator_expires_with_a_notice(self):
        channel, adapter, _store, _ = startup_channel(coordinator=False, facts=OTHER_FACTS)
        channel.STARTUP_HOLD_SECONDS = 0.0

        async def scenario():
            await channel.handle_event(
                human("@HermesBot please take this", message_id=113))
            await asyncio.sleep(0.2)
            await settle()

        run(scenario())
        texts = [sent["text"] for sent in channel._test_sender.sent]
        self.assertTrue(any("not ready" in t and "send it again" in t for t in texts), texts)
        self.assertEqual(adapter.prompts, [])

    def test_a_non_coordinator_posts_no_still_starting_notice_for_an_unaddressed_message(self):
        channel, _adapter, _store, _ = startup_channel(coordinator=False, facts=OTHER_FACTS)
        channel.STARTUP_HOLD_NOTICE_SECONDS = 0.0

        async def scenario():
            await channel.handle_event(human("not addressed to any one bot", message_id=114))
            await asyncio.sleep(0.2)

        run(scenario())
        texts = [sent["text"] for sent in channel._test_sender.sent]
        self.assertFalse([t for t in texts if "still starting" in t], texts)

    def test_general_messages_are_not_held(self):
        channel, _adapter, _store, _ = startup_channel()
        channel.STARTUP_HOLD_NOTICE_SECONDS = 0.0

        async def scenario():
            await channel.handle_event(
                event("@HermesBot a question in General", author_id=ADMIN_ID,
                      username="admin", is_bot=False, thread_id=None, message_id=115))
            await asyncio.sleep(0.2)

        run(scenario())
        texts = [sent["text"] for sent in channel._test_sender.sent]
        self.assertFalse([t for t in texts if "still starting" in t], texts)

    def test_state_ready_hook_runs_when_the_store_finishes_starting(self):
        channel, _adapter, _store, _ = startup_channel()
        called = []

        def ready():
            called.append(True)

        channel._on_state_ready = ready
        run(channel.state_link._start())
        self.assertEqual(called, [True])


if __name__ == "__main__":      # pragma: no cover
    unittest.main()
