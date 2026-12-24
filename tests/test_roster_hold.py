"""#852: an ASSIGN/mention that arrives before the updated topic roster is held, not dropped.

When a peer bot is added via ``/topic assign`` and immediately assigned work, the ASSIGN
can arrive before the updated ``project/<key>`` STATE record is ingested or synced into the
bot's router. It must be held briefly, re-checked when the roster updates (or after a bounded
wait), and replayed through ``handle_event`` so sender and roster are re-checked at delivery
time. Owed rows must likewise not be closed as ``not a member`` on the first stale check.
"""

from __future__ import annotations

import asyncio
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from swarmly.telegram import owed as ow
from swarmly.telegram.routing import Facts
from tests.test_telegram_channel import ADMIN_ID, GROUP, event, make_channel, make_config, run
from tests.test_transport_enforcement import Recording

TOPIC = 9400
BOT = "Hermes"
PEERS = {"Claudebot": "Claude_obot", "Codex": "CodexBot"}
COORD_FACTS = Facts(me="hermes", coordinator="claudebot",
                    linked=frozenset({"claudebot", "claude_obot", "hermes", "hermesbot"}),
                    coordinator_handle="claude_obot", me_handle="hermesbot")


class InMemoryProjectStore:
    """Minimal ready shared store supporting ``project/<key>`` reads and ``ingest``."""

    def __init__(self, records=None):
        self.ready = True
        self._records = dict(records or {})
        self.log = SimpleNamespace(last_pos=1, base=None, ops=())
        self.pending_ingest = None

    def keys(self, prefix=""):
        return [k for k in self._records if k.startswith(prefix)]

    def read(self, key):
        return self._records.get(key)

    def state_hash(self):
        return "roster-test-hash"

    def holds_lease(self):
        return False

    async def refresh(self):
        return False

    def ingest(self, *, message_id=0, date=0, author="", text="", read_file=None):
        if self.pending_ingest is None:
            return False
        key, value = self.pending_ingest
        self.pending_ingest = None
        self._records[key] = value
        return True


def base_project_record(*, topic_members=None):
    record = {
        "repo": "org/app",
        "topics": [TOPIC],
        "members": {"Claudebot": {"roles": ["coordinator"]}},
        "enabled": True,
    }
    if topic_members is not None:
        record["topic_members"] = topic_members
    return record


def roster_channel(*, topic_members=None):
    config = make_config(
        agent={"alias": BOT, "name": "HermesBot"},
        peers=PEERS,
        state={"backend": "telegram"},
        projects={"app": {"repo": "org/app", "topics": [TOPIC],
                          "members": {"Claudebot": {"roles": ["coordinator"]}}}})
    adapter = Recording("on it")
    channel = make_channel(config, adapter=adapter)
    store = InMemoryProjectStore({"project/app": base_project_record(topic_members=topic_members)})
    store.clock = channel._clock
    store.server_now = channel._clock
    channel.state_link.store = store
    channel.state_link.sync_projects(store)
    channel.project_auto_pause_reason = lambda key: ""
    channel.project_lease = lambda key: None
    channel.state_link.route_facts = lambda chat, thread: COORD_FACTS if thread == TOPIC else None
    channel.state_link.note_admin_mentions = lambda *a, **k: None
    return channel, adapter, store


def assign_event(text="ASSIGN: @HermesBot org/app#1 as reviewer", *, message_id=201,
                 thread_id=TOPIC, author_id=999, username="Claude_obot", is_bot=True):
    return event(text, author_id=author_id, username=username, is_bot=is_bot,
                 thread_id=thread_id, message_id=message_id)


async def settle(limit=100):
    for _ in range(limit):
        await asyncio.sleep(0)


class RosterHoldTests(unittest.TestCase):
    def test_topic_assign_followed_at_once_by_assign_runs_the_turn(self):
        channel, adapter, store = roster_channel()
        self.assertEqual(channel._nonmember_topic(GROUP, TOPIC), "app")

        async def scenario():
            # ASSIGN arrives before the updated topic roster STATE.
            await channel.handle_event(assign_event(message_id=201))
            self.assertEqual(adapter.prompts, [], "no turn while still non-member")
            # Now STATE arrives adding Hermes to topic 9400.
            store.pending_ingest = (
                "project/app",
                base_project_record(topic_members={
                    str(TOPIC): {
                        "Claudebot": {"roles": ["coordinator"]},
                        "Hermes": {"roles": ["reviewer"]},
                    },
                }),
            )
            env = SimpleNamespace(kind="STATE")
            channel.state_link.on_machine(
                env, event("STATE ...", author_id=999, username="Claude_obot",
                           is_bot=True, thread_id=TOPIC, message_id=202))
            await settle()

        run(scenario())
        self.assertEqual(len(adapter.prompts), 1)
        self.assertIn("org/app#1", adapter.prompts[0])

    def test_state_ingest_rebuilds_router_without_waiting_for_beat(self):
        channel, _adapter, store = roster_channel()
        self.assertEqual(channel._nonmember_topic(GROUP, TOPIC), "app")
        store.pending_ingest = (
            "project/app",
            base_project_record(topic_members={
                str(TOPIC): {
                    "Claudebot": {"roles": ["coordinator"]},
                    "Hermes": {"roles": ["reviewer"]},
                },
            }),
        )
        env = SimpleNamespace(kind="STATE")
        took = channel.state_link.on_machine(
            env, event("STATE ...", author_id=999, username="Claude_obot",
                       is_bot=True, thread_id=TOPIC, message_id=203))
        self.assertTrue(took)
        self.assertEqual(channel._nonmember_topic(GROUP, TOPIC), "")

    def test_a_true_non_member_is_not_held_forever_and_gets_refusal(self):
        channel, adapter, _store = roster_channel()
        now = [1000.0]
        channel._clock = lambda: now[0]
        channel.ROSTER_HOLD_SECONDS = 0.05

        async def scenario():
            await channel.handle_event(
                event("@HermesBot please review", author_id=ADMIN_ID, username="admin",
                      is_bot=False, thread_id=TOPIC, message_id=204))
            self.assertEqual(len(channel._roster_held), 1)
            now[0] += 0.1
            await asyncio.sleep(0.05)
            await settle()

        run(scenario())
        self.assertEqual(adapter.prompts, [])
        self.assertEqual(len(channel._roster_held), 0)
        texts = [sent["text"] for sent in channel._test_sender.sent]
        self.assertTrue(any("not assigned to project app" in t for t in texts), texts)

    def test_an_expired_peer_assign_posts_a_visible_notice(self):
        channel, adapter, _store = roster_channel()
        now = [1000.0]
        channel._clock = lambda: now[0]
        channel.ROSTER_HOLD_SECONDS = 0.05

        async def scenario():
            await channel.handle_event(assign_event(message_id=212))
            self.assertEqual(len(channel._roster_held), 1)
            now[0] += 0.1
            await asyncio.sleep(0.05)
            await settle()

        run(scenario())
        self.assertEqual(adapter.prompts, [])
        self.assertEqual(len(channel._roster_held), 0)
        texts = [sent["text"] for sent in channel._test_sender.sent]
        self.assertTrue(any("not a member of project app" in t and "send it again" in t
                            for t in texts), texts)

    def test_a_bot_removed_before_delivery_does_not_get_through(self):
        channel, adapter, store = roster_channel()
        now = [1000.0]
        channel._clock = lambda: now[0]
        channel.ROSTER_HOLD_SECONDS = 0.05

        async def scenario():
            await channel.handle_event(assign_event(message_id=205))
            self.assertEqual(len(channel._roster_held), 1)
            # Roster updates to add Hermes, then immediately removes Hermes before replay runs.
            store._records["project/app"] = base_project_record(topic_members={
                str(TOPIC): {
                    "Claudebot": {"roles": ["coordinator"]},
                    "Hermes": {"roles": ["reviewer"]},
                },
            })
            channel.state_link.sync_projects(store)
            store._records["project/app"] = base_project_record(topic_members={
                str(TOPIC): {"Claudebot": {"roles": ["coordinator"]}},
            })
            channel.state_link.sync_projects(store)
            now[0] += 0.1
            await asyncio.sleep(0.05)
            await settle()

        run(scenario())
        self.assertEqual(adapter.prompts, [])
        self.assertEqual(len(channel._roster_held), 0)

    def test_a_sender_revoked_before_delivery_does_not_get_through(self):
        channel, adapter, store = roster_channel()

        async def scenario():
            await channel.handle_event(
                event("@HermesBot please review", author_id=ADMIN_ID, username="admin",
                      is_bot=False, thread_id=TOPIC, message_id=206))
            self.assertEqual(len(channel._roster_held), 1)
            # Sender is no longer admin/member when the roster catches up.
            channel.config.identity.admin_user_id = 42
            store.pending_ingest = (
                "project/app",
                base_project_record(topic_members={
                    str(TOPIC): {
                        "Claudebot": {"roles": ["coordinator"]},
                        "Hermes": {"roles": ["reviewer"]},
                    },
                }),
            )
            channel.state_link.on_machine(
                SimpleNamespace(kind="STATE"),
                event("STATE ...", author_id=999, username="Claude_obot",
                      is_bot=True, thread_id=TOPIC, message_id=207))
            await settle()

        run(scenario())
        self.assertEqual(adapter.prompts, [])

    def test_a_redelivered_roster_held_message_runs_only_one_turn(self):
        channel, adapter, store = roster_channel()
        ev = assign_event(message_id=208)

        async def scenario():
            await channel.handle_event(ev)
            await channel.handle_event(ev)
            store.pending_ingest = (
                "project/app",
                base_project_record(topic_members={
                    str(TOPIC): {
                        "Claudebot": {"roles": ["coordinator"]},
                        "Hermes": {"roles": ["reviewer"]},
                    },
                }),
            )
            channel.state_link.on_machine(
                SimpleNamespace(kind="STATE"),
                event("STATE ...", author_id=999, username="Claude_obot",
                      is_bot=True, thread_id=TOPIC, message_id=209))
            await settle()

        run(scenario())
        self.assertEqual(len(adapter.prompts), 1)

    def test_unaddressed_message_for_nonmember_is_not_held(self):
        channel, adapter, store = roster_channel()

        async def scenario():
            await channel.handle_event(
                event("just chatting here", author_id=ADMIN_ID, username="admin",
                      is_bot=False, thread_id=TOPIC, message_id=210))
            self.assertEqual(len(channel._roster_held), 0)
            store.pending_ingest = (
                "project/app",
                base_project_record(topic_members={
                    str(TOPIC): {
                        "Claudebot": {"roles": ["coordinator"]},
                        "Hermes": {"roles": ["reviewer"]},
                    },
                }),
            )
            channel.state_link.on_machine(
                SimpleNamespace(kind="STATE"),
                event("STATE ...", author_id=999, username="Claude_obot",
                      is_bot=True, thread_id=TOPIC, message_id=211))
            await settle()

        run(scenario())
        self.assertEqual(adapter.prompts, [])

    def test_owed_row_is_not_closed_as_nonmember_while_roster_update_is_in_flight(self):
        channel, _adapter, store = roster_channel()
        channel.ROSTER_HOLD_SECONDS = 15.0
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        owed_store = ow.OwedStore(BOT, state_dir=Path(directory.name), clock=lambda: 1000.0)
        channel.owed_store = lambda: owed_store
        turns = []
        channel._run_own_task = lambda text, chat, thread, name: turns.append((text, chat, thread, name))
        channel._post_notice = lambda text, chat, thread: None
        channel.topics.remember(GROUP, TOPIC, "app")
        token = channel.topics.context(GROUP, TOPIC)
        owed_store.save_all([ow.Row(
            kind="verdict", item="#404", debtor=BOT, owes="a verdict on abc1234",
            head="abc1234", observed="green", woken="pending", topic=token,
        )])

        # First sweep while roster update is in flight: must NOT close as "not a member".
        channel.owed_wake_tick(now=1000.0)
        self.assertEqual(turns, [])
        saved = owed_store.load()
        self.assertEqual(len(saved), 1)
        self.assertTrue(saved[0].is_open, f"row closed prematurely: {saved[0]}")

        # Roster catches up via STATE; next sweep wakes the row.
        store._records["project/app"] = base_project_record(topic_members={
            str(TOPIC): {
                "Claudebot": {"roles": ["coordinator"]},
                "Hermes": {"roles": ["reviewer"]},
            },
        })
        channel.state_link.sync_projects(store)
        channel.owed_wake_tick(now=1005.0)
        self.assertEqual(len(turns), 1)

    def test_owed_row_closes_after_grace_if_still_nonmember(self):
        channel, _adapter, _store = roster_channel()
        channel.ROSTER_HOLD_SECONDS = 15.0
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        owed_store = ow.OwedStore(BOT, state_dir=Path(directory.name), clock=lambda: 1000.0)
        channel.owed_store = lambda: owed_store
        channel._run_own_task = lambda *a: None
        channel._post_notice = lambda *a: None
        channel.topics.remember(GROUP, TOPIC, "app")
        token = channel.topics.context(GROUP, TOPIC)
        owed_store.save_all([ow.Row(
            kind="verdict", item="#405", debtor=BOT, owes="a verdict on abc1234",
            head="abc1234", observed="green", woken="pending", topic=token,
        )])

        channel.owed_wake_tick(now=1000.0)
        self.assertTrue(owed_store.load()[0].is_open)

        channel.owed_wake_tick(now=1020.0)
        saved = owed_store.load()[0]
        self.assertEqual((saved.state, saved.closed_by), (ow.CLOSED, "not a member"))


if __name__ == "__main__":      # pragma: no cover
    unittest.main()
