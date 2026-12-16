"""Messages sent while the swarm is paused wait for /resume within a 24h expiry (#726).

A paused bot is reachable on Telegram but takes no turns. An addressed message must not
vanish: it is queued (durably) with its arrival time, delivered oldest-first when the pause
is lifted, and dropped only when older than the queue's 24-hour window.
"""

from __future__ import annotations

import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

from swarmly.telegram import inbox as inbox_mod
from tests.aio import run
from tests.test_telegram_channel import ADMIN_ID, event, make_channel, make_config
from tests.test_transport_enforcement import Recording

NOW = 1_800_000_000.0
QUOTA_ERROR = "Quota exceeded for this model. Please retry in 2h."


class ChannelCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.wall = {"t": NOW}

    def channel(self, recording=None, **overrides):
        config = make_config(**overrides)
        config.source_path = Path(self.tmp.name) / "config.yaml"
        # Per-test state under tmp without turning the gitbus on: a freeze yields the lease in a
        # worker thread, and on Windows a git child still touching the folder made the
        # TemporaryDirectory cleanup fail with WinError 32 (CI, PR #753).
        config.state.dir = self.tmp.name
        rec = recording or Recording("on it")
        channel = make_channel(config, adapter=rec)
        channel._wall = lambda: self.wall["t"]
        return channel, rec

    def admin_says(self, channel, text, message_id=10, thread_id=None):
        run(channel.handle_event(event(text, author_id=ADMIN_ID, username="alice",
                                       is_bot=False, message_id=message_id,
                                       thread_id=thread_id)))


class PauseQueueDeliveryTests(ChannelCase):
    def test_a_paused_message_reaches_the_adapter_after_resume(self):
        channel, adapter = self.channel()
        self.admin_says(channel, "/pause@HermesBot", message_id=10)
        self.admin_says(channel, "@HermesBot left while paused", message_id=11)
        self.assertEqual(adapter.prompts, [])
        self.admin_says(channel, "/resume@HermesBot", message_id=12)
        self.assertEqual(len(adapter.prompts), 1)
        self.assertIn("left while paused", adapter.prompts[0])

    def test_a_message_sent_while_paused_is_delivered_on_resume(self):
        channel, adapter = self.channel()
        self.admin_says(channel, "/pause@HermesBot", message_id=10)
        self.assertTrue(channel._frozen)
        self.admin_says(channel, "@HermesBot hello while paused", message_id=11)
        self.assertEqual(adapter.prompts, [])              # no turn while paused
        self.assertEqual(len(channel._paused_queue), 1)
        notices = [sent["text"] for sent in channel._test_sender.sent]
        self.assertTrue(any("queued" in text and "expires after 24h" in text
                            for text in notices), notices)
        self.admin_says(channel, "/resume@HermesBot", message_id=12)
        self.assertFalse(channel._frozen)
        self.assertEqual(len(channel._paused_queue), 0)
        self.assertEqual(len(adapter.prompts), 1)
        self.assertIn("hello while paused", adapter.prompts[0])
        self.assertTrue(any("on it" in sent["text"] for sent in channel._test_sender.sent))

    def test_bare_resume_delivers_queued_messages_for_a_non_coordinator(self):
        channel, adapter = self.channel()
        self.admin_says(channel, "/pause", message_id=10)
        self.assertTrue(channel._frozen)
        self.admin_says(channel, "@HermesBot are you there?", message_id=11)
        self.assertEqual(len(channel._paused_queue), 1)
        self.admin_says(channel, "/resume", message_id=12)
        self.assertFalse(channel._frozen)
        self.assertEqual(len(channel._paused_queue), 0)
        self.assertEqual(len(adapter.prompts), 1)
        self.assertIn("are you there", adapter.prompts[0])

    def test_queued_messages_deliver_in_arrival_order(self):
        channel, adapter = self.channel()
        self.admin_says(channel, "/pause@HermesBot", message_id=10)
        self.admin_says(channel, "@HermesBot first request", message_id=11)
        self.wall["t"] += 1
        self.admin_says(channel, "@HermesBot second request", message_id=12)
        self.assertEqual(len(channel._paused_queue), 2)
        self.admin_says(channel, "/resume@HermesBot", message_id=13)
        self.assertEqual(len(adapter.prompts), 2)
        self.assertIn("first request", adapter.prompts[0])
        self.assertIn("second request", adapter.prompts[1])

    def test_a_message_queued_while_pause_is_pending_delivers_on_resume(self):
        channel, adapter = self.channel()
        channel._pause_pending = True
        self.admin_says(channel, "@HermesBot held while pausing", message_id=11)
        self.assertEqual(adapter.prompts, [])
        self.assertEqual(len(channel._paused_queue), 1)
        notices = [sent["text"] for sent in channel._test_sender.sent]
        self.assertTrue(any("queued" in text and "pausing" in text
                            and "expires after 24h" in text for text in notices), notices)
        self.admin_says(channel, "/resume@HermesBot", message_id=12)
        self.assertFalse(channel._pause_pending)
        self.assertEqual(len(adapter.prompts), 1)
        self.assertIn("held while pausing", adapter.prompts[0])

    def test_a_command_is_not_queued_as_a_turn_while_paused(self):
        channel, adapter = self.channel()
        self.admin_says(channel, "/pause@HermesBot", message_id=10)
        self.admin_says(channel, "/stop@HermesBot", message_id=11)
        self.assertEqual(len(channel._paused_queue), 0)
        self.admin_says(channel, "/resume@HermesBot", message_id=12)
        self.assertEqual(adapter.prompts, [])

    def test_the_bots_own_self_task_is_not_queued_while_paused(self):
        channel, adapter = self.channel()
        self.admin_says(channel, "/pause@HermesBot", message_id=10)
        brief = replace(event("@HermesBot a brief the bot gave itself", author_id=ADMIN_ID,
                              username="alice", is_bot=False, message_id=11),
                        self_task=True)
        run(channel.handle_event(brief))
        self.assertEqual(len(channel._paused_queue), 0)
        self.admin_says(channel, "/resume@HermesBot", message_id=12)
        self.assertEqual(adapter.prompts, [])

    def test_a_machine_status_resume_delivers_queued_messages(self):
        channel, adapter = self.channel()
        self.admin_says(channel, "/pause@HermesBot", message_id=10)
        self.admin_says(channel, "@HermesBot queued before machine resume", message_id=11)
        self.assertEqual(len(channel._paused_queue), 1)
        run(channel.handle_event(event(
            "[A2A v1.1] STATUS to=Hermes intent=RESUME ref=pause", message_id=12)))
        self.assertFalse(channel._frozen)
        self.assertEqual(len(channel._paused_queue), 0)
        self.assertEqual(len(adapter.prompts), 1)
        self.assertIn("queued before machine resume", adapter.prompts[0])

    def test_a_restart_that_comes_up_unfrozen_delivers_the_queue(self):
        channel, adapter = self.channel()
        self.admin_says(channel, "/pause@HermesBot", message_id=10)
        self.admin_says(channel, "@HermesBot queued before an unfrozen restart", message_id=11)
        self.assertEqual(len(channel._paused_queue), 1)
        channel._freeze_state_path().unlink()        # freeze gone, queue file left behind
        again, adapter2 = self.channel()

        async def scenario():
            import asyncio
            await again._restore_freeze_state()
            for _ in range(30):
                await asyncio.sleep(0)

        run(scenario())
        self.assertFalse(again._frozen)
        self.assertEqual(len(again._paused_queue), 0)
        self.assertEqual(len(adapter2.prompts), 1)
        self.assertIn("queued before an unfrozen restart", adapter2.prompts[0])

    def test_an_unaddressed_message_is_not_queued(self):
        channel, adapter = self.channel()
        self.admin_says(channel, "/pause@HermesBot", message_id=10)
        self.admin_says(channel, "just chatting with the group", message_id=11)
        self.assertEqual(len(channel._paused_queue), 0)
        self.admin_says(channel, "/resume@HermesBot", message_id=12)
        self.assertEqual(adapter.prompts, [])

    def test_a_peer_bot_message_is_not_queued_while_paused(self):
        channel, adapter = self.channel()
        self.admin_says(channel, "/pause@HermesBot", message_id=10)
        run(channel.handle_event(event("@HermesBot please review this", username="CodexBot",
                                       is_bot=True, message_id=11)))
        self.assertEqual(len(channel._paused_queue), 0)
        self.admin_says(channel, "/resume@HermesBot", message_id=12)
        self.assertEqual(adapter.prompts, [])

    def test_queued_turns_in_different_topics_start_concurrently(self):
        import asyncio
        channel, _adapter = self.channel()
        self.admin_says(channel, "/pause@HermesBot", message_id=10)
        self.admin_says(channel, "@HermesBot topic one", message_id=11, thread_id=101)
        self.admin_says(channel, "@HermesBot topic two", message_id=12, thread_id=102)
        real_handle = channel.handle_event
        started = []
        release = asyncio.Event()

        async def fake_handle(queued):
            started.append((queued.thread_id, queued.text))
            await release.wait()

        channel.handle_event = fake_handle

        async def scenario():
            resume = asyncio.ensure_future(real_handle(event(
                "/resume@HermesBot", author_id=ADMIN_ID, username="alice", is_bot=False,
                message_id=13)))
            for _ in range(100):
                if len(started) == 2:
                    break
                await asyncio.sleep(0)
            both = len(started)
            release.set()
            await resume
            return both

        self.assertEqual(run(scenario()), 2)
        self.assertEqual({item[0] for item in started}, {101, 102})

    def test_queued_turns_in_one_topic_do_not_overlap_and_keep_order(self):
        import asyncio
        channel, _adapter = self.channel()
        self.admin_says(channel, "/pause@HermesBot", message_id=10)
        self.admin_says(channel, "@HermesBot first same topic", message_id=11, thread_id=101)
        self.wall["t"] += 1
        self.admin_says(channel, "@HermesBot second same topic", message_id=12, thread_id=101)
        real_handle = channel.handle_event
        started = []
        active = {"now": 0, "max": 0}

        async def fake_handle(queued):
            active["now"] += 1
            active["max"] = max(active["max"], active["now"])
            started.append(queued.text)
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            active["now"] -= 1

        channel.handle_event = fake_handle

        async def scenario():
            await real_handle(event("/resume@HermesBot", author_id=ADMIN_ID, username="alice",
                                    is_bot=False, message_id=13))

        run(scenario())
        self.assertEqual(active["max"], 1)
        self.assertEqual(len(started), 2)
        self.assertIn("first same topic", started[0])
        self.assertIn("second same topic", started[1])

    def test_uneven_topics_drain_without_two_turns_in_one_topic(self):
        import asyncio
        channel, _adapter = self.channel()
        self.admin_says(channel, "/pause@HermesBot", message_id=10)
        self.admin_says(channel, "@HermesBot a first", message_id=11, thread_id=101)
        self.wall["t"] += 1
        self.admin_says(channel, "@HermesBot a second", message_id=12, thread_id=101)
        self.wall["t"] += 1
        self.admin_says(channel, "@HermesBot b only", message_id=13, thread_id=102)
        real_handle = channel.handle_event
        started = []
        active = {101: 0, 102: 0}
        peak = {101: 0, 102: 0}

        async def fake_handle(queued):
            topic = queued.thread_id
            active[topic] += 1
            peak[topic] = max(peak[topic], active[topic])
            started.append((topic, queued.text))
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            active[topic] -= 1

        channel.handle_event = fake_handle

        async def scenario():
            await real_handle(event("/resume@HermesBot", author_id=ADMIN_ID, username="alice",
                                    is_bot=False, message_id=14))

        run(scenario())
        self.assertEqual(peak, {101: 1, 102: 1})
        self.assertEqual(len(started), 3)
        topic_101 = [text for topic, text in started if topic == 101]
        self.assertIn("a first", topic_101[0])
        self.assertIn("a second", topic_101[1])
        self.assertIn("b only", [text for topic, text in started if topic == 102][0])

    def test_a_queue_storage_failure_does_not_fail_the_update(self):
        channel, adapter = self.channel()
        self.admin_says(channel, "/pause@HermesBot", message_id=10)
        with mock.patch.object(channel._paused_queue, "add",
                               side_effect=RuntimeError("disk full")):
            self.admin_says(channel, "@HermesBot could not be queued", message_id=11)
        self.assertEqual(len(channel._paused_queue), 0)
        self.assertEqual(adapter.prompts, [])
        self.admin_says(channel, "/resume@HermesBot", message_id=12)
        self.assertEqual(adapter.prompts, [])

    def test_a_malformed_queued_event_is_skipped_and_the_next_is_delivered(self):
        channel, adapter = self.channel()
        self.admin_says(channel, "/pause@HermesBot", message_id=10)
        self.admin_says(channel, "@HermesBot good queued message", message_id=11)
        channel._paused_queue._entries.insert(
            0, {"at": NOW - 1, "event": {"text": "missing ids"}})
        self.admin_says(channel, "/resume@HermesBot", message_id=12)
        self.assertEqual(len(channel._paused_queue), 0)
        self.assertEqual(len(adapter.prompts), 1)
        self.assertIn("good queued message", adapter.prompts[0])

    def test_resume_keeps_later_same_topic_entries_on_disk_while_the_first_turn_runs(self):
        import asyncio
        channel, _adapter = self.channel()
        self.admin_says(channel, "/pause@HermesBot", message_id=10)
        for message_id, text in ((11, "first on disk"), (12, "second on disk"),
                                 (13, "third on disk")):
            self.admin_says(channel, f"@HermesBot {text}", message_id=message_id, thread_id=101)
        real_handle = channel.handle_event
        started = []
        gate = asyncio.Event()

        async def fake_handle(queued):
            started.append(queued.text)
            await gate.wait()

        channel.handle_event = fake_handle
        on_disk = []

        async def scenario():
            resume = asyncio.ensure_future(real_handle(event(
                "/resume@HermesBot", author_id=ADMIN_ID, username="alice", is_bot=False,
                message_id=14)))
            for _ in range(100):
                if started:
                    break
                await asyncio.sleep(0)
            disk = inbox_mod.PausedQueue(channel._paused_queue.path)
            on_disk.extend(entry["event"]["text"] for entry in disk._entries)
            gate.set()
            await resume

        run(scenario())
        self.assertEqual(len(on_disk), 2)
        self.assertTrue(any("second on disk" in text for text in on_disk), on_disk)
        self.assertTrue(any("third on disk" in text for text in on_disk), on_disk)
        self.assertEqual(len(started), 3)
        self.assertIn("first on disk", started[0])
        self.assertIn("second on disk", started[1])
        self.assertIn("third on disk", started[2])

    def test_a_delivery_paused_before_its_turn_restores_and_does_not_reply(self):
        channel, adapter = self.channel()
        self.admin_says(channel, "/pause@HermesBot", message_id=10)
        self.admin_says(channel, "@HermesBot paused while waiting", message_id=11)
        original_at = channel._paused_queue._entries[0]["at"]

        async def freeze_on_take(lock):
            await lock.acquire()
            channel._set_frozen(True, "pause")

        channel._take_turn = freeze_on_take
        self.wall["t"] += 5
        self.admin_says(channel, "/resume@HermesBot", message_id=12)
        self.assertEqual(adapter.prompts, [])
        self.assertEqual(len(channel._paused_queue), 1)
        self.assertEqual(channel._paused_queue._entries[0]["at"], original_at)

    def test_a_queued_turn_paused_before_its_turn_goes_back_to_the_queue(self):
        channel, adapter = self.channel()
        self.admin_says(channel, "/pause@HermesBot", message_id=10)
        self.admin_says(channel, "@HermesBot resumed but paused again", message_id=11)
        original_at = channel._paused_queue._entries[0]["at"]
        before = len(channel._test_sender.sent)

        async def freeze_on_route(queued):
            if not (queued.text or "").startswith("/"):
                channel._set_frozen(True, "pause")
            return False, None

        channel._absorb_split = freeze_on_route
        self.wall["t"] += 700
        self.admin_says(channel, "/resume@HermesBot", message_id=12)
        self.assertEqual(adapter.prompts, [])
        self.assertEqual(len(channel._paused_queue), 1)
        self.assertEqual(channel._paused_queue._entries[0]["at"], original_at)
        after = [sent["text"] for sent in channel._test_sender.sent[before:]]
        self.assertFalse(any("Your message is queued" in text for text in after), after)

    def test_a_pause_and_resume_during_delivery_still_delivers_the_rest(self):
        import asyncio
        channel, adapter = self.channel()
        self.admin_says(channel, "/pause@HermesBot", message_id=10)
        self.admin_says(channel, "@HermesBot first across topics", message_id=11, thread_id=101)
        self.admin_says(channel, "@HermesBot second across topics", message_id=12, thread_id=102)
        real_handle = channel.handle_event
        started = []
        gate = asyncio.Event()

        async def fake_handle(queued):
            started.append(queued.text)
            if "first" in queued.text:
                channel._set_frozen(True, "pause")
                await gate.wait()
            else:
                await asyncio.sleep(0)

        channel.handle_event = fake_handle

        async def scenario():
            channel._set_frozen(False, None)
            for _ in range(100):
                if len(started) >= 1:
                    break
                await asyncio.sleep(0)
            await asyncio.sleep(0)             # let the second entry see the pause
            self.assertEqual(len(channel._paused_queue), 1)
            channel._set_frozen(False, None)   # resume while the first turn is still running
            gate.set()
            for _ in range(100):
                if len(started) >= 2 and not channel._paused_queue:
                    break
                await asyncio.sleep(0)

        run(scenario())
        self.assertEqual(len(started), 2)
        self.assertIn("first", started[0])
        self.assertIn("second", started[1])
        self.assertEqual(len(channel._paused_queue), 0)

    def test_a_pause_during_delivery_keeps_the_rest_queued(self):
        class FreezeOnFirst(Recording):
            def __init__(self):
                super().__init__("on it")
                self.channel = None

            async def respond(self, message):
                reply = await super().respond(message)
                if self.channel is not None:
                    self.channel._set_frozen(True, "pause")
                return reply

        adapter = FreezeOnFirst()
        channel, _ = self.channel(recording=adapter)
        adapter.channel = channel
        self.admin_says(channel, "/pause@HermesBot", message_id=10)
        self.admin_says(channel, "@HermesBot first queued", message_id=11)
        self.admin_says(channel, "@HermesBot second queued", message_id=12)
        self.admin_says(channel, "/resume@HermesBot", message_id=13)
        self.assertEqual(len(adapter.prompts), 1)
        self.assertIn("first queued", adapter.prompts[0])
        self.assertEqual(len(channel._paused_queue), 1)
        channel._set_frozen(False, None)
        run(channel._drain_paused_queue())
        self.assertEqual(len(adapter.prompts), 2)
        self.assertIn("second queued", adapter.prompts[1])

    def test_draining_while_still_paused_delivers_nothing(self):
        channel, adapter = self.channel()
        self.admin_says(channel, "/pause@HermesBot", message_id=10)
        self.admin_says(channel, "@HermesBot stays queued", message_id=11)
        run(channel._drain_paused_queue())
        self.assertEqual(adapter.prompts, [])
        self.assertEqual(len(channel._paused_queue), 1)

    def test_a_control_note_resume_delivers_the_queue(self):
        import asyncio

        async def scenario():
            channel, adapter = self.channel()
            await channel.handle_event(event("/pause@HermesBot", author_id=ADMIN_ID,
                                             username="alice", is_bot=False, message_id=10))
            await channel.handle_event(event("@HermesBot after control resume",
                                             author_id=ADMIN_ID, username="alice",
                                             is_bot=False, message_id=11))
            channel._run_control_now("bot.resume")
            for _ in range(30):
                await asyncio.sleep(0)
            return adapter.prompts

        prompts = run(scenario())
        self.assertEqual(len(prompts), 1)
        self.assertIn("after control resume", prompts[0])

    def test_queued_message_survives_a_restart_while_paused(self):
        channel, adapter = self.channel()
        self.admin_says(channel, "/pause@HermesBot", message_id=10)
        self.admin_says(channel, "@HermesBot survives restart", message_id=11)
        self.assertEqual(len(channel._paused_queue), 1)
        again, adapter2 = self.channel()
        run(again._restore_freeze_state())
        self.assertTrue(again._frozen)
        self.assertEqual(len(again._paused_queue), 1)
        self.admin_says(again, "/resume@HermesBot", message_id=12)
        self.assertEqual(len(adapter2.prompts), 1)
        self.assertIn("survives restart", adapter2.prompts[0])
        self.assertEqual(len(again._paused_queue), 0)
        third, adapter3 = self.channel()
        run(third._restore_freeze_state())
        self.assertFalse(third._frozen)
        self.assertEqual(len(third._paused_queue), 0)


class PauseQueueExpiryTests(ChannelCase):
    def test_a_message_within_the_window_is_delivered_at_exactly_24_hours(self):
        channel, adapter = self.channel()
        self.admin_says(channel, "/pause@HermesBot", message_id=10)
        self.admin_says(channel, "@HermesBot exactly at the window edge", message_id=11)
        self.wall["t"] += inbox_mod.PAUSE_MAX_AGE_SECONDS
        self.admin_says(channel, "/resume@HermesBot", message_id=12)
        self.assertEqual(len(adapter.prompts), 1)
        self.assertIn("window edge", adapter.prompts[0])

    def test_a_message_older_than_the_window_is_dropped_on_resume(self):
        channel, adapter = self.channel()
        self.admin_says(channel, "/pause@HermesBot", message_id=10)
        self.admin_says(channel, "@HermesBot too old to deliver", message_id=11)
        self.wall["t"] += inbox_mod.PAUSE_MAX_AGE_SECONDS + 1
        with self.assertLogs("swarmly.telegram", level="WARNING") as captured:
            self.admin_says(channel, "/resume@HermesBot", message_id=12)
        self.assertEqual(adapter.prompts, [])
        self.assertEqual(len(channel._paused_queue), 0)
        self.assertTrue(any("older than 24 h" in record.getMessage()
                            for record in captured.records), captured.output)


class NonPauseFreezeTests(ChannelCase):
    def test_a_quota_freeze_does_not_queue_messages(self):
        channel, adapter = self.channel(adapter={"type": "claude"})
        for _ in range(channel.config.limits.quota_freeze_threshold):
            run(channel._note_adapter_failure(QUOTA_ERROR))
        self.assertTrue(channel._frozen)
        self.assertEqual(channel._freeze_ref, "quota")
        self.admin_says(channel, "@HermesBot during quota freeze", message_id=11)
        self.assertEqual(len(channel._paused_queue), 0)
        self.assertEqual(adapter.prompts, [])

    def test_a_security_stop_does_not_queue_messages(self):
        channel, adapter = self.channel()
        channel._set_frozen(True, "honeytoken")
        self.admin_says(channel, "@HermesBot during security stop", message_id=11)
        self.assertEqual(len(channel._paused_queue), 0)
        self.assertEqual(adapter.prompts, [])


class PausedQueueUnitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.wall = {"t": NOW}
        self.path = Path(self.tmp.name) / "paused-queue.json"
        self.queue = inbox_mod.PausedQueue(self.path, clock=lambda: self.wall["t"])

    def ev(self, text, message_id, **extra):
        return event(text, author_id=ADMIN_ID, username="alice", is_bot=False,
                     message_id=message_id, **extra)

    def test_add_take_dedupes_message_id_and_persists_across_loads(self):
        self.assertTrue(self.queue.add(self.ev("one", 1)))
        self.assertTrue(self.queue.add(self.ev("one again", 1)))   # same message id
        self.assertEqual(len(self.queue), 1)
        again = inbox_mod.PausedQueue(self.path, clock=lambda: self.wall["t"])
        self.assertEqual(len(again), 1)
        entry, expired = again.take()
        self.assertEqual(expired, [])
        rebuilt = inbox_mod.event_from(entry["event"], type(self.ev("x", 1)))
        self.assertEqual((rebuilt.text, rebuilt.message_id), ("one", 1))
        self.assertEqual(len(again), 0)
        self.assertFalse(self.path.exists())

    def test_max_entries_keeps_the_newest_entries(self):
        queue = inbox_mod.PausedQueue(self.path, clock=lambda: self.wall["t"], max_entries=2)
        for index in (1, 2, 3):
            queue.add(self.ev(f"message {index}", index))
            self.wall["t"] += 1
        self.assertEqual(len(queue), 2)
        first, _ = queue.take()
        second, _ = queue.take()
        self.assertEqual((first["event"]["text"], second["event"]["text"]),
                         ("message 2", "message 3"))

    def test_attachments_and_fields_round_trip_and_clear_removes_the_file(self):
        with_attachment = self.ev("with file", 9, thread_id=7,
                                  attachments=[{"name": "a.txt", "file_id": "f1"}])
        self.queue.add(with_attachment)
        entry, _ = self.queue.take()
        rebuilt = inbox_mod.event_from(entry["event"], type(with_attachment))
        self.assertEqual(rebuilt.thread_id, 7)
        self.assertEqual(rebuilt.attachments, [{"name": "a.txt", "file_id": "f1"}])
        self.queue.add(self.ev("left", 10))
        self.queue.clear()
        self.assertEqual(len(self.queue), 0)
        self.assertFalse(self.path.exists())

    def test_a_malformed_queue_file_is_ignored(self):
        self.path.write_text("{not-json", encoding="utf-8")
        self.assertEqual(len(inbox_mod.PausedQueue(self.path)), 0)
        self.path.write_text('{"entries": [{"at": 1, "event": "bad"}, {"at": 5, '
                             '"event": {"text": "ok", "chat_id": 1}}]}', encoding="utf-8")
        self.assertEqual(len(inbox_mod.PausedQueue(self.path)), 1)

    def test_take_for_takes_only_its_own_topic_oldest_entry(self):
        self.queue.add(self.ev("other chat oldest", 1, chat_id=9002, thread_id=7))
        self.wall["t"] += 1
        self.queue.add(self.ev("other thread", 2, chat_id=9001, thread_id=8))
        self.wall["t"] += 1
        self.queue.add(self.ev("own topic oldest", 3, chat_id=9001, thread_id=7))
        self.wall["t"] += 1
        self.queue.add(self.ev("own topic newer", 4, chat_id=9001, thread_id=7))
        self.wall["t"] += 1
        self.queue.add(self.ev("other thread newer", 5, chat_id=9001, thread_id=8))
        entry, expired = self.queue.take_for(9001, 7)
        self.assertEqual(expired, [])
        self.assertEqual(entry["event"]["text"], "own topic oldest")
        second, _ = self.queue.take_for(9001, 7)
        self.assertEqual(second["event"]["text"], "own topic newer")
        self.assertEqual(len(self.queue), 3)
        other, _ = self.queue.take_for(9001, 8)
        self.assertEqual(other["event"]["text"], "other thread")
        last, _ = self.queue.take_for(9002, 7)
        self.assertEqual(last["event"]["text"], "other chat oldest")

    def test_restore_keeps_the_entry_place_and_original_expiry(self):
        self.queue.add(self.ev("first", 1))
        self.wall["t"] += 1
        self.queue.add(self.ev("second", 2))
        first, _ = self.queue.take()
        self.wall["t"] += 1
        self.queue.add(self.ev("third", 3))
        self.queue.restore(first)
        self.assertEqual([self.queue.take()[0]["event"]["text"] for _ in range(3)],
                         ["first", "second", "third"])
        self.queue.add(self.ev("old", 4))
        old, _ = self.queue.take()
        self.wall["t"] += inbox_mod.PAUSE_MAX_AGE_SECONDS + 1
        self.queue.restore(old)
        taken, expired = self.queue.take()
        self.assertIsNone(taken)
        self.assertEqual([item["event"]["text"] for item in expired], ["old"])

    def test_restore_respects_the_entry_ceiling(self):
        queue = inbox_mod.PausedQueue(self.path, clock=lambda: self.wall["t"], max_entries=1)
        queue.add(self.ev("old", 1))
        entry, _ = queue.take()
        self.wall["t"] += 1
        queue.add(self.ev("new", 2))
        with self.assertLogs("swarmly.telegram", level="WARNING") as captured:
            queue.restore(entry)
        self.assertEqual(len(queue), 1)
        self.assertEqual(queue.take()[0]["event"]["text"], "new")
        self.assertTrue(any("dropped" in record.getMessage() for record in captured.records))


if __name__ == "__main__":      # pragma: no cover
    unittest.main()
