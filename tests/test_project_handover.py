"""The hand-over post and per-project lessons (dashboard v2 §6.3, slice 5.5 #646).

When a project's lease moves, the transport posts the brief into the project's topic, the last
round when the topic has recorded round state, and, when the project has an open tracking
issue, a pointer to its living plan in that issue; the acting coordinator's first turn carries
the same plan pointer and round state, so it starts with the same context the coordinator that
was already running had. A project's lessons are kept in their own files (§6.3: project
memory is per project).
"""

from __future__ import annotations

import asyncio
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from swarmly.state import keys as K
from swarmly.state.telegram_store import TelegramStore
from swarmly.telegram.adapters import EchoAdapter
from swarmly.telegram.adapters.base import AdapterReply
from swarmly.telegram.config import AgentConfig
from swarmly.telegram.presence import Presence, Pulse
from swarmly.telegram.topic_memory import TopicMemory
from tests.test_state_store import Clock, FakeGroup, FakeIO
from tests.test_telegram_channel import ADMIN_ID, event, make_channel, make_config

GROUP = -1001234567890
PROJECT = "app"
TOPIC = 9646
OTHER = 9647
NOW = "2026-01-01T00:00:00Z"
MEMBERS = {"Reasonix": {"roles": ["coordinator"]},
           "Hermes": {"roles": ["reviewer"]},
           "Codex": {"roles": ["developer"]}}
TASK = "Build the dashboard v2 slices, Phase 5"
PROGRESS = "#645 landed; #646 is the hand-over post"


def tracking_link(item="651", ident="L1"):
    return {"id": ident, "provider": "github", "kind": "issue", "role": "tracking",
            "ref": f"https://github.com/org/app/issues/{item}", "title": f"#{item} tracking",
            "added_by": "Hermes", "added_at": NOW}


def project_config(alias="Hermes", **projects):
    return make_config(agent={"alias": alias}, state={"backend": "telegram"},
                       projects=projects or {PROJECT: {"repo": "org/app",
                                                       "topics": [TOPIC, OTHER],
                                                       "members": dict(MEMBERS)}})


class Sent:
    """Records what the channel would post, with the destination it chose."""

    def __init__(self):
        self.calls = []

    async def __call__(self, text, reply_to_message_id=None, **kwargs):
        self.calls.append((text, kwargs))
        return text

    def handovers(self):
        return [(text, kwargs) for text, kwargs in self.calls
                if "coordinator lease" in text or "acting coordinator" in text]


class TurnRecorder(EchoAdapter):
    """A session-resuming runtime that keeps every prompt it is handed."""

    KEEPS_TOPIC_SESSION = True

    def __init__(self):
        super().__init__("Hermes")
        self.prompts = []
        self.session = "s-1"

    def session_for(self, context_id):
        return self.session

    async def respond(self, message):
        self.prompts.append(message.text)
        return AdapterReply(text="[Hermes] noted")


class HandoverCase(unittest.TestCase):
    def setUp(self):
        self.loop = asyncio.new_event_loop()
        self.addCleanup(self.loop.close)
        self.server = Clock()
        self.group = FakeGroup(self.server)

    def channel(self, config=None, *, up=("Hermes",)):
        config = config or project_config()
        channel = make_channel(config)
        alias = str(config.identity.alias)
        store = TelegramStore(alias, FakeIO(self.group, alias), clock=self.server)
        store.CONFIRM_SECONDS = 0.0
        self.group.stores[alias] = store
        self.loop.run_until_complete(store.start())
        channel.state_link.store = store
        channel._lease_clock = self.server
        channel.__dict__["_loop"] = self.loop
        channel.presence_clock = self.server
        table = Presence(self.server(), down_after=60.0, grace=0.0)
        channel._presence = table
        for who in up:
            table.note(Pulse(alias=who, at=self.server()))
        for who in ("Hermes", "Reasonix", "Codex"):
            if who not in up:
                table.note(Pulse(alias=who, at=self.server() - 120.0))
        return channel, store

    def seed_topic_memory(self, channel, thread=TOPIC, *, progress=PROGRESS):
        memory = channel._topic_memory
        memory.record(GROUP, thread, "alice", TASK, message_id=thread + 1)
        memory.record(GROUP, thread, "Codex", progress, message_id=thread + 5)

    def holder_with_plan(self, store, item="651", thread=TOPIC):
        """Reasonix holds project app's lease and its topic carries the tracking link (#686).

        Only the swarm lease holder may write the project's topic records, so Hermes (up and
        online) writes the seeded plan before the project lease lapses and Hermes claims.
        """
        record = {"topic_id": thread, "chat_id": GROUP, "title": "Project app",
                  "status": "open", "opened_by": "Hermes", "opened_at": NOW,
                  "links": [tracking_link(item)], "agents": {}, "history": []}
        other, _holder_store = self.channel(project_config(alias="Reasonix"),
                                            up=("Reasonix", "Hermes"))
        other.check_project_leases(now=self.server())
        self.loop.run_until_complete(
            store.write(K.LEASE, {"holder": "Hermes", "term": 1, "ttl": 86400.0},
                        confirm=True))
        result = self.loop.run_until_complete(
            store.write(K.topic(thread), record, confirm=True))
        self.assertTrue(getattr(result, "applied", True), result)
        self.loop.run_until_complete(store.refresh())
        self.server.t += 3600                      # the project lease TTL is 600 s
        return other

    def claim(self, channel):
        """The project lease moves to Hermes: the beat runs through check_lease, as it does."""
        self.loop.run_until_complete(channel.check_lease(now=self.server()))

    def lapse(self, holder="Reasonix"):
        """*holder* held project app's lease and the TTL lapsed: the next claim is a move.

        Register this channel's store before the holder's, so the claim reaches the store
        this test observes (the fake group delivers a write to every store already up).
        """
        other, _store = self.channel(project_config(alias=holder), up=(holder, "Hermes"))
        other.check_project_leases(now=self.server())
        self.server.t += 3600                      # the lease TTL is 600 s
        return other

    def message(self, thread=TOPIC, message_id=1):
        return event("what is next here?", author_id=ADMIN_ID, username="alice",
                     is_bot=False, thread_id=thread, chat_id=GROUP, message_id=message_id)


class RoundStateTests(unittest.TestCase):
    """The last round state the hand-over carries: the task, the progress and the recent posts."""

    def memory(self):
        memory = TopicMemory(None)
        memory.record(GROUP, TOPIC, "alice", TASK, message_id=TOPIC + 1)
        memory.record(GROUP, TOPIC, "Codex", PROGRESS, message_id=TOPIC + 5)
        memory.record(GROUP, TOPIC, "Codex", "a plain line", message_id=TOPIC + 6)
        return memory

    def state(self, memory, thread=TOPIC):
        """The last-round block; an assertion, not an AttributeError, when it is missing."""
        self.assertTrue(callable(getattr(memory, "round_state", None)),
                        "topic memory has no last-round state")
        return memory.round_state(GROUP, thread)

    def test_round_state_names_the_task_progress_and_latest_messages(self):
        text = self.state(self.memory())
        self.assertIn(TASK, text)
        self.assertIn(PROGRESS, text)
        self.assertIn("a plain line", text)

    def test_round_state_is_capped(self):
        memory = TopicMemory(None)
        memory.record(GROUP, TOPIC, "alice", TASK, message_id=TOPIC + 1)
        for index in range(40):
            memory.record(GROUP, TOPIC, "Codex", f"#64{index} " + "x" * 400,
                          message_id=TOPIC + 10 + index)
        self.assertLessEqual(len(self.state(memory)), 1200)

    def test_an_unknown_topic_has_no_round_state(self):
        self.assertEqual(self.state(self.memory(), 9999), "")


class HandoverPostTests(HandoverCase):
    """The post: once per fresh claim, into the project's topic, with brief and round state."""

    def test_the_first_claim_of_a_project_posts_nothing(self):
        """Review of #666: a new project (or a lease turned on) has not moved anywhere."""
        channel, _store = self.channel(project_config(alias="Reasonix"), up=("Reasonix",))
        self.seed_topic_memory(channel)
        sent = Sent()
        channel.send = sent
        self.claim(channel)
        self.assertEqual(sent.handovers(), [])

    def test_a_moved_project_claim_posts_the_brief_and_the_last_round(self):
        channel, _store = self.channel()
        self.seed_topic_memory(channel)
        sent = Sent()
        channel.send = sent
        self.lapse()                                      # Reasonix held, then it lapsed

        self.claim(channel)

        handovers = sent.handovers()
        self.assertEqual(len(handovers), 1, sent.calls)
        text, kwargs = handovers[0]
        self.assertIn("Project brief for app", text)             # 5.4's brief
        self.assertIn(TASK, text)                                # the last round state
        self.assertIn(PROGRESS, text)
        self.assertEqual(kwargs.get("thread_id"), TOPIC)
        self.assertEqual(kwargs.get("chat_id"), GROUP)
        self.assertTrue(kwargs.get("notice"), "a transport notice, not a model post")

    def test_the_hand_over_post_points_the_acting_coordinator_at_the_plan(self):
        """#686: the hand-over post says to read the living plan in the tracking issue."""
        channel, store = self.channel()
        self.seed_topic_memory(channel)
        self.holder_with_plan(store, item="651")
        sent = Sent()
        channel.send = sent
        self.claim(channel)

        handovers = sent.handovers()
        self.assertEqual(len(handovers), 1, sent.calls)
        self.assertIn("Read the plan in #651 before acting.", handovers[0][0])
        self.assertIn("#651 (tracking)", handovers[0][0])       # the brief still lists it

    def test_a_hand_over_with_no_tracking_issue_has_no_plan_pointer(self):
        channel, _store = self.channel()
        self.seed_topic_memory(channel)
        sent = Sent()
        channel.send = sent
        self.lapse()
        self.claim(channel)

        text = sent.handovers()[0][0]
        self.assertNotIn("Read the plan in", text)
        self.assertIn("Project brief for app", text)            # positive control

    def test_a_renewal_does_not_post_the_hand_over_again(self):
        channel, _store = self.channel()
        self.seed_topic_memory(channel)
        sent = Sent()
        channel.send = sent
        self.lapse()
        self.claim(channel)
        self.assertEqual(len(sent.handovers()), 1, sent.calls)
        self.loop.run_until_complete(channel.check_lease(now=self.server() + 5))
        self.assertEqual(len(sent.handovers()), 1, sent.calls)

    def test_a_project_this_bot_no_longer_coordinates_owes_no_hand_over(self):
        channel, _store = self.channel(up=("Hermes", "Reasonix"))
        channel._handover_pending[PROJECT] = "a stale round"
        channel.check_project_leases(now=self.server())     # the regular coordinator is up
        self.assertNotIn(PROJECT, channel._handover_pending)

    def test_the_hand_over_names_the_topic_the_round_was_in(self):
        channel, _store = self.channel()
        channel.topics.remember(GROUP, OTHER, "The other project topic")
        self.seed_topic_memory(channel, TOPIC)
        self.seed_topic_memory(channel, OTHER, progress="#646 hand-over in the other topic")
        channel.topics.touch(GROUP, TOPIC, when=self.server() - 600)
        channel.topics.touch(GROUP, OTHER, when=self.server() - 10)
        channel.send = Sent()
        self.lapse()
        self.claim(channel)                       # the post went to OTHER
        # 5.8 (§6.2): one bot online auto-pauses the project, so the second member is up now;
        # the hand-over prompt is what this test reads.
        channel._presence.note(Pulse(alias="Codex", at=self.server()))
        recorder = TurnRecorder()
        channel._adapter_for = lambda chat_id, thread_id: recorder

        self.loop.run_until_complete(channel.handle_event(self.message(thread=TOPIC)))
        prompt = recorder.prompts[0]
        self.assertIn("The other project topic", prompt)      # says which topic it describes
        self.assertIn("#646 hand-over in the other topic", prompt)

    def test_the_post_goes_to_the_projects_most_recently_active_topic(self):
        channel, _store = self.channel()
        self.seed_topic_memory(channel, TOPIC)
        self.seed_topic_memory(channel, OTHER)
        channel.topics.touch(GROUP, TOPIC, when=self.server() - 600)
        channel.topics.touch(GROUP, OTHER, when=self.server() - 10)
        sent = Sent()
        channel.send = sent
        self.lapse()
        self.claim(channel)
        handovers = sent.handovers()
        self.assertEqual(len(handovers), 1, sent.calls)
        self.assertEqual(handovers[0][1].get("thread_id"), OTHER)


class HandoverTurnTests(HandoverCase):
    """The acting coordinator's first turn sees the round state, then it is spent."""

    def test_the_first_turn_after_the_hand_over_carries_the_round_state(self):
        channel, _store = self.channel()
        self.seed_topic_memory(channel)
        channel.send = Sent()
        self.lapse()
        self.claim(channel)
        # 5.8 (§6.2): one bot online auto-pauses the project, so the second member is up now.
        channel._presence.note(Pulse(alias="Codex", at=self.server()))
        recorder = TurnRecorder()
        channel._adapter_for = lambda chat_id, thread_id: recorder

        self.loop.run_until_complete(channel.handle_event(self.message()))
        self.assertEqual(len(recorder.prompts), 1, recorder.prompts)
        self.assertIn("Last round in topic #9646", recorder.prompts[0])
        self.assertIn(PROGRESS, recorder.prompts[0])
        self.assertIn("Project brief for app", recorder.prompts[0])   # 5.4 still rides

        self.loop.run_until_complete(channel.handle_event(self.message(message_id=2)))
        self.assertEqual(len(recorder.prompts), 2, recorder.prompts)
        self.assertNotIn("Last round in topic", recorder.prompts[1])      # spent once

    def test_the_first_turn_after_the_hand_over_points_at_the_tracking_issue(self):
        """#686: the acting coordinator's first turn says to read the plan before acting."""
        channel, store = self.channel()
        self.seed_topic_memory(channel)
        self.holder_with_plan(store, item="651")
        channel.send = Sent()
        self.claim(channel)
        channel._presence.note(Pulse(alias="Codex", at=self.server()))
        recorder = TurnRecorder()
        channel._adapter_for = lambda chat_id, thread_id: recorder

        self.loop.run_until_complete(channel.handle_event(self.message()))
        prompt = recorder.prompts[0]
        self.assertIn("Read the plan in #651 before acting.", prompt)
        self.assertIn("Last round in topic #9646", prompt)       # positive control

        self.loop.run_until_complete(channel.handle_event(self.message(message_id=2)))
        self.assertNotIn("Read the plan in", recorder.prompts[1])         # spent once

    def test_a_hand_over_without_round_state_still_points_at_the_plan(self):
        """No last-round block is no excuse to leave the successor without the plan."""
        channel, store = self.channel()                 # topic memory starts empty
        self.holder_with_plan(store, item="651")
        channel.send = Sent()
        self.claim(channel)
        channel._presence.note(Pulse(alias="Codex", at=self.server()))
        recorder = TurnRecorder()
        channel._adapter_for = lambda chat_id, thread_id: recorder

        self.loop.run_until_complete(channel.handle_event(self.message()))
        self.assertIn("Read the plan in #651 before acting.", recorder.prompts[0])


def config_with_project(tmp: str) -> AgentConfig:
    """A config with a state folder and project ``app`` bound to TOPIC."""
    data = {
        "agent": {"name": "HermesBot", "alias": "Hermes", "bot_token": "123456:TEST",
                  "home_channel_id": GROUP, "admin_user_id": ADMIN_ID},
        "peers": {"Codex": "CodexBot"},
        "adapter": {"type": "echo"},
        "limits": {"min_seconds_between_messages": 0,
                   "min_seconds_between_agent_turns": 0},
        "fallback": {"gitbus_root": tmp},
        "projects": {PROJECT: {"repo": "org/app", "topics": [TOPIC],
                               "members": dict(MEMBERS)}},
    }
    return AgentConfig.from_dict(data, source_path=Path(tmp) / "config.yaml")


class PerProjectLessonsTests(unittest.TestCase):
    """§6.3: a bot's lessons are kept per project; General keeps the global file."""

    def channel(self, tmp):
        from swarmly.telegram.poll import state_dir
        config = config_with_project(tmp)
        channel = make_channel(config)
        return channel, state_dir(config) / "memory-hermes-app.md"

    def project_event(self):
        return event("@here next", author_id=ADMIN_ID, username="alice", is_bot=False,
                     thread_id=TOPIC, chat_id=GROUP)

    def test_a_project_turn_reads_the_project_lessons(self):
        with TemporaryDirectory() as tmp:
            channel, path = self.channel(tmp)
            path.write_text("- the project's own lesson: #646 hand-overs\n", encoding="utf-8")
            channel.lessons.save("- the global lesson")
            note = channel._memory_note(self.project_event())
            self.assertIn("the project's own lesson", note)          # positive control
            self.assertIn("the global lesson", note)                 # the project supplements it
            self.assertIn("Your lessons for project app", note)      # ... under its own heading
            general = channel._memory_note(event("@here next", author_id=ADMIN_ID,
                                                 username="alice", is_bot=False))
            self.assertIn("the global lesson", general)

    def test_a_memory_block_in_a_project_topic_writes_the_project_file(self):
        with TemporaryDirectory() as tmp:
            channel, path = self.channel(tmp)
            body = channel.apply_memory_block(
                "done\nMEMORY:\n- learned in app\nEND MEMORY", self.project_event())
            self.assertEqual(body, "done")                           # never posted
            self.assertTrue(path.exists(), "no project lessons file was written")
            self.assertIn("learned in app", path.read_text(encoding="utf-8"))
            self.assertNotIn("learned in app", channel.lessons.text())

    def test_memory_clear_says_which_file_it_cleared(self):
        with TemporaryDirectory() as tmp:
            channel, path = self.channel(tmp)
            path.write_text("- a project lesson\n", encoding="utf-8")
            answer = channel._memory_command(
                event("/memory clear", author_id=ADMIN_ID, username="alice", is_bot=False,
                      thread_id=TOPIC, chat_id=GROUP))
            self.assertIn("memory-hermes-app.md", answer)
            self.assertIn("global memory is unchanged", answer)

    def test_the_project_files_live_beside_the_global_ones(self):
        with TemporaryDirectory() as tmp:
            config = config_with_project(tmp)
            from swarmly.telegram.lessons import memory_path, turns_path
            try:
                project_memory = memory_path(config, PROJECT).name
                project_turns = turns_path(config, PROJECT).name
            except TypeError:
                self.fail("the lessons paths take no project")
            self.assertEqual(project_memory, "memory-hermes-app.md")
            self.assertEqual(project_turns, "memory-turns-hermes-app.json")
            self.assertEqual(memory_path(config).name, "memory-hermes.md")


if __name__ == "__main__":      # pragma: no cover
    unittest.main()
