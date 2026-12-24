"""The desk's store and pulse view (dashboard v2 §3.3, slice 2.3, #578).

The acceptance is the issue's: with the same recorded updates, the desk's view equals a
worker's -- the same store hash, keys, lease and pulse table -- and it is rebuilt from the pin.
"""

from __future__ import annotations

import asyncio
import json
import unittest
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from swarmly.state import keys as K
from swarmly.state.telegram_store import TelegramStore
from swarmly.telegram.desk.config import DeskConfig
from swarmly.telegram.owed import Row
from swarmly.telegram.desk.state import DeskState
from swarmly.telegram.presence import Pulse
from swarmly.telegram.state_link import ChannelIO, ReadOnlyStoreError
from swarmly.telegram.wire import Envelope, MessageType, format_message, parse_message
from tests.test_state_link import link_for
from tests.test_state_store import Clock, FakeGroup, FakeIO
from tests.test_telegram_channel import GROUP, event, make_channel, make_config

PEER_ID = 7777


def desk_config(tmp, **overrides):
    desk = {"name": "SwarmDeskBot", "bot_token": "1:x", "home_channel_id": GROUP,
            "admin_user_id": 42, "state_dir": tmp}
    desk.update(overrides)
    return DeskConfig.from_dict({"desk": desk})


class RecordingIO(FakeIO):
    def __init__(self, group, alias):
        super().__init__(group, alias)
        self.lines = []

    async def post_line(self, text):
        posted = await super().post_line(text)
        self.lines.append((posted.message_id, text))
        return posted


class TestTheStoreView(unittest.TestCase):
    def test_the_desk_sees_what_a_worker_sees(self):
        clock = Clock()
        group = FakeGroup(clock)
        with TemporaryDirectory() as tmp:
            worker = link_for(group, "Claudebot", clock)
            desk = DeskState(desk_config(tmp), clock=clock,
                             store=TelegramStore("desk", FakeIO(group, "desk"), clock=clock))
            group.stores["desk"] = desk.link.store

            async def go():
                await worker.store.start()
                await desk.start()
                writer = TelegramStore("writer", FakeIO(group, "writer"), clock=clock)
                group.stores["writer"] = writer
                await writer.start()
                await writer.claim_lease(600)
                await writer.write("agent/DeepSeek/profile", {"model": "flash"})
                await writer.write("topic/7", {"title": "round"})
                await worker.store.refresh()
                await desk.link.store.refresh()
                desk.link.refresh_quarantine()
            asyncio.run(go())

            view = desk.snapshot()
            self.assertTrue(view["ready"])
            self.assertEqual(view["hash"], worker.store.state_hash())
            self.assertEqual(sorted(view["values"]), worker.store.keys())
            for key in worker.store.keys():
                self.assertEqual(view["values"][key], worker.store.read(key), key)
            self.assertEqual(view["lease"]["holder"], "writer")
            self.assertEqual(view["lease"]["term"], worker.store.lease().term)

    def test_a_state_line_arrives_through_the_desk_handler(self):
        clock = Clock()
        group = FakeGroup(clock)
        with TemporaryDirectory() as tmp:
            io = RecordingIO(group, "Claudebot")
            writer = TelegramStore("Claudebot", io, clock=clock)
            group.stores["Claudebot"] = writer
            desk = DeskState(desk_config(tmp), clock=clock,
                             store=TelegramStore("desk", FakeIO(group, "desk"), clock=clock))

            async def go():
                await writer.start()
                await desk.start()
                await writer.claim_lease(600)
                await writer.write("topic/7", {"title": "from-line"})
                # Every line is what the desk would receive from Telegram, in order (the
                # lease first: the write names its term).
                for message_id, line in io.lines:
                    ev = event(line, author_id=PEER_ID, username="Claudebot", is_bot=True,
                               chat_id=GROUP, message_id=message_id,
                               raw=SimpleNamespace(chat=SimpleNamespace(type="group"),
                                                   date=clock()))
                    self.assertTrue(desk.on_message(ev))
            asyncio.run(go())
            self.assertEqual(desk.snapshot()["values"].get("topic/7"),
                             {"title": "from-line"})

    def test_a_fresh_desk_is_rebuilt_from_the_pin(self):
        clock = Clock()
        group = FakeGroup(clock)
        with TemporaryDirectory() as tmp:
            async def go():
                writer = TelegramStore("writer", FakeIO(group, "writer"), clock=clock)
                group.stores["writer"] = writer
                await writer.start()
                await writer.claim_lease(600)
                await writer.write("topic/7", {"title": "pinned"})
                clock.t += 120
                self.assertTrue(await writer.publish_snapshot())
                desk = DeskState(desk_config(tmp), clock=clock,
                                 store=TelegramStore("desk", FakeIO(group, "desk"),
                                                     clock=clock))
                await desk.start()
                return desk.snapshot()
            view = asyncio.run(go())
            self.assertTrue(view["ready"])
            self.assertEqual(view["values"].get("topic/7"), {"title": "pinned"})
            self.assertEqual(view["lease"]["holder"], "writer")

    def test_a_configured_state_topic_is_used_for_the_pin(self):
        with TemporaryDirectory() as tmp:
            desk = DeskState(desk_config(tmp, state_topic_id=1234))
        self.assertEqual(asyncio.run(desk.channel._ensure_pulse_topic()), 1234)

    def test_a_store_that_is_not_started_says_so(self):
        with TemporaryDirectory() as tmp:
            desk = DeskState(desk_config(tmp))
        self.assertFalse(desk.snapshot()["ready"])
        self.assertEqual(desk.snapshot()["values"], {})


class DownloadBot:
    """The desk bot's file download: the fake group's file for that message id."""

    def __init__(self, group):
        self.group = group

    async def download(self, file_id, destination):
        destination.write(self.group.files[int(file_id)][1])
        return destination


class PinShadowRecoveryTests(unittest.TestCase):
    """#962: the newest pin is not a SNAPSHOT; a cacheless desk must still get the state."""

    def seed_writer(self, clock, group):
        writer = TelegramStore("Claudebot", FakeIO(group, "Claudebot"), clock=clock)
        writer.CONFIRM_SECONDS = 0.0
        group.stores["Claudebot"] = writer
        return writer

    def test_a_fresh_desk_without_a_roster_refuses_the_file_and_reads_the_pin(self):
        clock = Clock()
        group = FakeGroup(clock)
        writer = self.seed_writer(clock, group)
        row = Row(kind="handoff", item="#962", debtor="deepseek", owes="a review",
                  writer="claudebot", key_extra="tg-7", created_at=1000.0)

        async def seed():
            await writer.start()
            await writer.claim_lease(10 ** 6)
            await writer.write("quarantine/Codex", {"event": "evt-1", "reason": "honeytoken"})
            await writer.write("agent/claudebot/owed", {"rows": [row.to_dict()]})
            await writer.write(K.ADMIN_INBOX, {"thread_id": 77, "bound_by": 42})
            clock.t += 120
            self.assertTrue(await writer.publish_snapshot())
            group.pin_dashboard()                         # hides the snapshot from getChat
            return writer.snapshot_message
        old = asyncio.run(seed())
        with TemporaryDirectory() as tmp:
            desk = DeskState(desk_config(tmp), clock=clock, bot=DownloadBot(group),
                             store=TelegramStore("desk", FakeIO(group, "desk"), clock=clock))

            async def go():
                await desk.start()
                self.assertEqual(desk.snapshot()["position"], 0)   # shadowed at startup
                self.assertTrue(await writer.restore_from_cache())
                fresh = writer.snapshot_message
                caption, _data = group.files[fresh]
                ev = event(caption, author_id=PEER_ID, username="Claudebot", is_bot=True,
                           chat_id=GROUP, message_id=fresh,
                           raw=SimpleNamespace(chat=SimpleNamespace(type="group"), date=clock(),
                                               document=SimpleNamespace(file_id=str(fresh))))
                self.assertTrue(desk.on_message(ev))
                for _ in range(10):
                    await asyncio.sleep(0)
                    waiting = [t for t in getattr(desk.link, "_tasks", set()) if not t.done()]
                    if not waiting:
                        break
                    await asyncio.gather(*waiting)
                return desk.snapshot(), desk.owed(), desk.admin_inbox_topic_id(), fresh
            view, owed, inbox, fresh = asyncio.run(go())
            self.assertNotEqual(fresh, old)
            self.assertTrue(view["ready"])
            self.assertEqual(view["position"], writer.log.last_pos)
            self.assertEqual(view["hash"], writer.state_hash())
            self.assertIn("codex", view["quarantine"])
            self.assertEqual(view["quarantine"]["codex"]["event"], "evt-1")
            self.assertEqual([r.item for r in owed], ["#962"])
            self.assertEqual(inbox, 77)

    def test_a_forged_live_snapshot_from_a_non_holder_is_refused_and_the_pin_wins(self):
        clock = Clock()
        group = FakeGroup(clock)
        writer = self.seed_writer(clock, group)

        async def seed():
            await writer.start()
            await writer.claim_lease(10 ** 6)
            await writer.write("topic/7", {"title": "pinned-true"})
            clock.t += 120
            self.assertTrue(await writer.publish_snapshot())
            return writer.snapshot_message
        true_pin = asyncio.run(seed())
        caption, data = group.files[true_pin]
        forged = json.loads(data.decode("utf-8"))
        forged["holder"] = "Mallory"
        forged["term"] = 99
        lease = forged["entries"][K.LEASE]["value"]
        lease["holder"] = "Mallory"
        lease["term"] = 99
        forged_id = next(group.ids)
        group.files[forged_id] = (caption, json.dumps(forged).encode("utf-8"))
        with TemporaryDirectory() as tmp:
            store = TelegramStore("desk", FakeIO(group, "desk"), clock=clock)
            desk = DeskState(desk_config(tmp), clock=clock, bot=DownloadBot(group), store=store)

            async def go():
                await desk.start()                       # reads the true pin: Claudebot, term 1
                before = desk.snapshot()
                reads = []
                original = store.io.pinned

                async def counted():
                    reads.append(1)
                    return await original()
                store.io.pinned = counted
                ev = event(caption, author_id=PEER_ID, username="Mallory", is_bot=True,
                           chat_id=GROUP, message_id=forged_id,
                           raw=SimpleNamespace(chat=SimpleNamespace(type="group"), date=clock(),
                                               document=SimpleNamespace(file_id=str(forged_id))))
                self.assertTrue(desk.on_message(ev))
                for _ in range(10):
                    await asyncio.sleep(0)
                    waiting = [t for t in getattr(desk.link, "_tasks", set()) if not t.done()]
                    if not waiting:
                        break
                    await asyncio.gather(*waiting)
                return before, desk.snapshot(), len(reads)
            before, after, pin_reads = asyncio.run(go())
            self.assertEqual(after["hash"], before["hash"])
            self.assertEqual(after["position"], before["position"])
            self.assertEqual(after["lease"]["holder"], "claudebot")
            self.assertEqual(after["values"].get("topic/7"), {"title": "pinned-true"})
            self.assertGreater(pin_reads, 0, "a refused live snapshot must fall back to the pin")

    def test_a_fresh_desk_heals_from_the_repaired_pin_without_a_file_in_the_line(self):
        clock = Clock()
        group = FakeGroup(clock)
        writer = self.seed_writer(clock, group)

        async def seed():
            await writer.start()
            await writer.claim_lease(10 ** 6)
            await writer.write("topic/7", {"title": "recovered"})
            clock.t += 120
            self.assertTrue(await writer.publish_snapshot())
            return writer.snapshot_message
        old = asyncio.run(seed())
        group.pin_dashboard()
        with TemporaryDirectory() as tmp:
            desk = DeskState(desk_config(tmp), clock=clock,
                             store=TelegramStore("desk", FakeIO(group, "desk"), clock=clock))

            async def go():
                await desk.start()
                self.assertEqual(desk.snapshot()["position"], 0)
                self.assertTrue(await writer.restore_from_cache())
                caption, _data = group.files[writer.snapshot_message]
                ev = event(caption, author_id=PEER_ID, username="Claudebot", is_bot=True,
                           chat_id=GROUP, message_id=writer.snapshot_message,
                           raw=SimpleNamespace(chat=SimpleNamespace(type="group"), date=clock()))
                self.assertTrue(desk.on_message(ev))
                for _ in range(10):
                    await asyncio.sleep(0)
                    waiting = [t for t in getattr(desk.link, "_tasks", set()) if not t.done()]
                    if not waiting:
                        break
                    await asyncio.gather(*waiting)
                return desk.snapshot()
            view = asyncio.run(go())
            self.assertNotEqual(writer.snapshot_message, old)
            self.assertGreater(view["position"], 0)
            self.assertEqual(view["values"].get("topic/7"), {"title": "recovered"})
            self.assertEqual(view["hash"], writer.state_hash())


    # -- #976: the desk resolves a SNAPSHOT sender's handle to its swarm alias -------------
    async def _settle(self, desk):
        for _ in range(20):
            await asyncio.sleep(0)
            waiting = [t for t in getattr(desk.link, "_tasks", set()) if not t.done()]
            if not waiting:
                break
            await asyncio.gather(*waiting)

    @staticmethod
    def _snapshot_event(caption, clock, file_id, *, username, message_id):
        return event(caption, author_id=PEER_ID, username=username, is_bot=True,
                     chat_id=GROUP, message_id=message_id,
                     raw=SimpleNamespace(chat=SimpleNamespace(type="group"), date=clock(),
                                         document=SimpleNamespace(file_id=str(file_id))))

    def _seed_desk_state(self, clock, group, profiles):
        """A holder (alias Claudebot, handle Claude_obot) with an old pinned snapshot."""
        writer = self.seed_writer(clock, group)
        stores = {"Claudebot": writer}
        for alias in profiles:
            if alias == "Claudebot":
                continue
            other = TelegramStore(alias, FakeIO(group, alias), clock=clock)
            other.CONFIRM_SECONDS = 0.0
            group.stores[alias] = other
            stores[alias] = other

        async def seed():
            for store in stores.values():
                await store.start()
            await writer.claim_lease(10 ** 6)
            for alias, profile in profiles.items():
                await stores[alias].write(K.agent(alias, "profile"), profile)
            await writer.write("topic/7", {"n": 1})
            clock.t += 120
            self.assertTrue(await writer.publish_snapshot())
            return writer.snapshot_message
        return writer, asyncio.run(seed())

    def test_a_desk_with_state_adopts_a_live_snapshot_from_the_holders_handle(self):
        clock = Clock()
        group = FakeGroup(clock)
        writer, old = self._seed_desk_state(clock, group, {
            "Claudebot": {"alias": "Claudebot", "handle": "Claude_obot"}})
        with TemporaryDirectory() as tmp:
            desk = DeskState(desk_config(tmp), clock=clock, bot=DownloadBot(group),
                             store=TelegramStore("desk", FakeIO(group, "desk"), clock=clock))

            async def go():
                await desk.start()
                before = desk.snapshot()
                self.assertEqual(before["lease"]["holder"], "claudebot")
                self.assertEqual(before["values"].get("topic/7"), {"n": 1})
                await writer.write("topic/7", {"n": 2})
                clock.t += 120
                self.assertTrue(await writer.publish_snapshot())
                fresh = writer.snapshot_message
                self.assertNotEqual(fresh, old)
                group.pin_dashboard()                 # hides the snapshot from getChat
                caption, _data = group.files[fresh]
                reads = []
                original = desk.link.store.io.pinned

                async def counted():
                    reads.append(1)
                    return await original()
                desk.link.store.io.pinned = counted
                ev = self._snapshot_event(caption, clock, fresh,
                                          username="Claude_obot", message_id=fresh)
                self.assertTrue(desk.on_message(ev))
                await self._settle(desk)
                return desk.snapshot(), len(reads)

            view, pin_reads = asyncio.run(go())
            self.assertEqual(view["values"].get("topic/7"), {"n": 2})
            self.assertEqual(view["position"], writer.log.last_pos)
            self.assertEqual(view["hash"], writer.state_hash())
            self.assertEqual(pin_reads, 0, "the live snapshot was adopted, not re-read from pin")

    def test_live_snapshots_from_another_bot_or_an_unknown_handle_are_refused(self):
        clock = Clock()
        group = FakeGroup(clock)
        writer, _old = self._seed_desk_state(clock, group, {
            "Claudebot": {"alias": "Claudebot", "handle": "Claude_obot"},
            "DeepSeek": {"alias": "DeepSeek", "handle": "DeepSeek_dd_bot"}})
        with TemporaryDirectory() as tmp:
            desk = DeskState(desk_config(tmp), clock=clock, bot=DownloadBot(group),
                             store=TelegramStore("desk", FakeIO(group, "desk"), clock=clock))

            async def go():
                await desk.start()
                before = desk.snapshot()
                await writer.write("topic/7", {"n": 2})
                clock.t += 120
                self.assertTrue(await writer.publish_snapshot())
                fresh = writer.snapshot_message
                group.pin_dashboard()
                caption, _data = group.files[fresh]
                reads = []
                original = desk.link.store.io.pinned

                async def counted():
                    reads.append(1)
                    return await original()
                desk.link.store.io.pinned = counted
                for username in ("DeepSeek_dd_bot", "StrangerBot"):
                    ev = self._snapshot_event(caption, clock, fresh, username=username,
                                              message_id=next(group.ids))
                    self.assertTrue(desk.on_message(ev))
                    await self._settle(desk)
                return before, desk.snapshot(), len(reads)

            before, after, pin_reads = asyncio.run(go())
            self.assertEqual(after["hash"], before["hash"])
            self.assertEqual(after["position"], before["position"])
            self.assertEqual(after["lease"]["holder"], "claudebot")
            self.assertEqual(after["values"].get("topic/7"), {"n": 1})
            self.assertGreater(pin_reads, 0, "refused live snapshots fall back to the pin")

    def test_a_username_equal_to_the_holder_alias_but_another_agent_is_refused(self):
        clock = Clock()
        group = FakeGroup(clock)
        writer, _old = self._seed_desk_state(clock, group, {
            "Claudebot": {"alias": "Claudebot", "handle": "Claude_obot"},
            "Mallory": {"alias": "Mallory", "handle": "Claudebot"}})
        with TemporaryDirectory() as tmp:
            desk = DeskState(desk_config(tmp), clock=clock, bot=DownloadBot(group),
                             store=TelegramStore("desk", FakeIO(group, "desk"), clock=clock))

            async def go():
                await desk.start()
                before = desk.snapshot()
                await writer.write("topic/7", {"n": 2})
                clock.t += 120
                self.assertTrue(await writer.publish_snapshot())
                fresh = writer.snapshot_message
                group.pin_dashboard()
                caption, _data = group.files[fresh]
                reads = []
                original = desk.link.store.io.pinned

                async def counted():
                    reads.append(1)
                    return await original()
                desk.link.store.io.pinned = counted
                # Mallory's Telegram username is "Claudebot" (the holder's alias), carrying
                # the holder's own snapshot file: it must still be refused.
                ev = self._snapshot_event(caption, clock, fresh, username="Claudebot",
                                          message_id=fresh)
                self.assertTrue(desk.on_message(ev))
                await self._settle(desk)
                return before, desk.snapshot(), len(reads)

            before, after, pin_reads = asyncio.run(go())
            self.assertEqual(after["hash"], before["hash"])
            self.assertEqual(after["position"], before["position"])
            self.assertEqual(after["values"].get("topic/7"), {"n": 1})
            self.assertGreater(pin_reads, 0, "the impostor snapshot must fall back to the pin")

    def test_an_unknown_username_equal_to_the_holder_alias_is_refused(self):
        clock = Clock()
        group = FakeGroup(clock)
        writer, _old = self._seed_desk_state(clock, group, {
            "Claudebot": {"alias": "Claudebot", "handle": "Claude_obot"}})
        with TemporaryDirectory() as tmp:
            desk = DeskState(desk_config(tmp), clock=clock, bot=DownloadBot(group),
                             store=TelegramStore("desk", FakeIO(group, "desk"), clock=clock))

            async def go():
                await desk.start()
                before = desk.snapshot()
                await writer.write("topic/7", {"n": 2})
                clock.t += 120
                self.assertTrue(await writer.publish_snapshot())
                fresh = writer.snapshot_message
                group.pin_dashboard()
                caption, _data = group.files[fresh]
                ev = self._snapshot_event(caption, clock, fresh, username="Claudebot",
                                          message_id=fresh)
                self.assertTrue(desk.on_message(ev))
                await self._settle(desk)
                return before, desk.snapshot()

            before, after = asyncio.run(go())
            self.assertEqual(after["hash"], before["hash"])
            self.assertEqual(after["position"], before["position"])
            self.assertEqual(after["values"].get("topic/7"), {"n": 1})

    def test_a_peer_cannot_forge_the_holder_alias_in_its_profile(self):
        clock = Clock()
        group = FakeGroup(clock)
        writer, _old = self._seed_desk_state(clock, group, {
            "Claudebot": {"alias": "Claudebot", "handle": "Claude_obot"},
            # Mallory's own key, but its body claims the holder's alias.
            "Mallory": {"alias": "Claudebot", "handle": "Mallory_bot"}})
        with TemporaryDirectory() as tmp:
            desk = DeskState(desk_config(tmp), clock=clock, bot=DownloadBot(group),
                             store=TelegramStore("desk", FakeIO(group, "desk"), clock=clock))

            async def go():
                await desk.start()
                before = desk.snapshot()
                self.assertEqual(before["lease"]["holder"], "claudebot")
                await writer.write("topic/7", {"n": 2})
                clock.t += 120
                self.assertTrue(await writer.publish_snapshot())
                fresh = writer.snapshot_message
                caption, data = group.files[fresh]
                forged = json.loads(data.decode("utf-8"))
                forged["entries"]["topic/7"]["value"] = {"n": 99}
                forged_id = next(group.ids)
                group.files[forged_id] = (caption, json.dumps(forged).encode("utf-8"))
                group.pin_dashboard()
                reads = []
                original = desk.link.store.io.pinned

                async def counted():
                    reads.append(1)
                    return await original()
                desk.link.store.io.pinned = counted
                ev = self._snapshot_event(caption, clock, forged_id,
                                          username="Mallory_bot", message_id=forged_id)
                self.assertTrue(desk.on_message(ev))
                await self._settle(desk)
                return before, desk.snapshot(), len(reads)

            before, after, pin_reads = asyncio.run(go())
            self.assertEqual(after["hash"], before["hash"])
            self.assertEqual(after["position"], before["position"])
            self.assertEqual(after["values"].get("topic/7"), {"n": 1})
            self.assertGreater(pin_reads, 0, "the forged snapshot must fall back to the pin")

    def test_an_ambiguous_handle_is_refused(self):
        clock = Clock()
        group = FakeGroup(clock)
        writer, _old = self._seed_desk_state(clock, group, {
            "Claudebot": {"alias": "Claudebot", "handle": "Claude_obot"},
            "Mallory": {"alias": "Mallory", "handle": "Claude_obot"}})
        with TemporaryDirectory() as tmp:
            desk = DeskState(desk_config(tmp), clock=clock, bot=DownloadBot(group),
                             store=TelegramStore("desk", FakeIO(group, "desk"), clock=clock))

            async def go():
                await desk.start()
                before = desk.snapshot()
                await writer.write("topic/7", {"n": 2})
                clock.t += 120
                self.assertTrue(await writer.publish_snapshot())
                fresh = writer.snapshot_message
                group.pin_dashboard()
                caption, _data = group.files[fresh]
                ev = self._snapshot_event(caption, clock, fresh, username="Claude_obot",
                                          message_id=fresh)
                self.assertTrue(desk.on_message(ev))
                await self._settle(desk)
                return before, desk.snapshot()

            before, after = asyncio.run(go())
            self.assertEqual(after["hash"], before["hash"])
            self.assertEqual(after["position"], before["position"])
            self.assertEqual(after["values"].get("topic/7"), {"n": 1})


class TestPulses(unittest.TestCase):
    def _pulse_event(self):
        pulse = Pulse(alias="Codex", at=1000.0, rev="abc123", role="reviewer", term=3,
                      busy_since=990.0, frozen=False,
                      status={"at": 1000.0, "works": ["t-1"]})
        line = format_message(Envelope(type=MessageType.STATUS, to="*", intent="PULSE",
                                       ref="@Codex"),
                              json.dumps(pulse.to_dict(), sort_keys=True))
        ev = event(line, author_id=PEER_ID, username="Codex", is_bot=True, chat_id=GROUP,
                   message_id=5, raw=SimpleNamespace(chat=SimpleNamespace(type="group")))
        envelope, _body = parse_message(line)
        return envelope, ev

    def test_a_telegram_pulse_matches_a_workers_table(self):
        worker = make_channel(make_config())
        worker.presence_clock = lambda: 1000.0
        with TemporaryDirectory() as tmp:
            desk = DeskState(desk_config(tmp), clock=worker.presence_clock)
            envelope, ev = self._pulse_event()
            worker._note_peer_liveness(envelope, ev)
            self.assertTrue(desk.on_message(ev))
            theirs = worker.presence().peers["Codex"]
            ours = desk.presence.peers["Codex"]
            for field in ("last_seen", "busy_since", "frozen", "term", "rev", "role",
                          "snapshot"):
                self.assertEqual(getattr(ours, field), getattr(theirs, field), field)
            self.assertEqual(desk.snapshot()["pulses"]["Codex"]["status"], "busy")

    def test_pulses_from_the_refs_feed_the_same_table(self):
        clock = Clock()
        with TemporaryDirectory() as tmp:
            desk = DeskState(desk_config(tmp), clock=clock)
        pulses = {"DeepSeek": Pulse(alias="DeepSeek", at=clock.t, rev="r1").to_dict()}
        self.assertEqual(desk.note_pulses(pulses), 1)
        self.assertEqual(desk.pulse_view()["DeepSeek"]["rev"], "r1")
        self.assertEqual(desk.pulse_view()["DeepSeek"]["status"], "up")


class TestReadOnly(unittest.TestCase):
    class FakeStore:
        ready = True

        async def start(self):
            return None

        def keys(self, prefix=""):
            return []

        def read(self, key):
            return None

    def test_start_skips_the_local_sync_hooks(self):
        clock = Clock()
        with TemporaryDirectory() as tmp:
            desk = DeskState(desk_config(tmp), clock=clock)
        calls = []
        desk.link.store = self.FakeStore()
        desk.link.sync_approvals = lambda store: calls.append("approvals")
        desk.link.sync_projects = lambda store: calls.append("projects")
        asyncio.run(desk.link._start())
        self.assertEqual(calls, [])

    def test_a_permitted_write_is_refused_by_the_store(self):
        from swarmly.state import keys as K
        from swarmly.state.telegram_store import StoreError
        clock = Clock()
        with TemporaryDirectory() as tmp:
            desk = DeskState(desk_config(tmp), clock=clock)
        store = TelegramStore("desk", ChannelIO(desk.channel, read_only=True), clock=clock)
        with self.assertRaises(StoreError):
            asyncio.run(store.write(K.probe("desk", "beat"), {"at": 1.0}))
        self.assertEqual(store.log.last_pos, 0)

    def test_the_desk_never_beats_the_store(self):
        clock = Clock()
        with TemporaryDirectory() as tmp:
            desk = DeskState(desk_config(tmp), clock=clock)
        self.assertTrue(desk.link.read_only)
        self.assertEqual(asyncio.run(desk.link.beat()), "read-only")

    def test_a_read_only_channel_io_refuses_every_write(self):
        io = ChannelIO(SimpleNamespace(bot=None), read_only=True)
        for write in (lambda: io.post_line("x"), lambda: io.post_file("x", b"", "x"),
                      lambda: io.pin(1), lambda: io.unpin(1)):
            with self.assertRaises(ReadOnlyStoreError):
                asyncio.run(write())

    def test_an_edited_worker_pulse_notes_liveness(self):
        clock = Clock()
        with TemporaryDirectory() as tmp:
            desk = DeskState(desk_config(tmp), clock=clock)
        pulse = Pulse(alias="Codex", at=clock(), rev="abc123", role="reviewer", term=3)
        line = format_message(
            Envelope(type=MessageType.STATUS, to="*", intent="PULSE", ref="@CodexBot"),
            json.dumps(pulse.to_dict()))
        ev = event(line, author_id=PEER_ID, username="CodexBot", is_bot=True,
                   chat_id=GROUP, message_id=91)
        self.assertTrue(desk.on_edited_message(ev))
        self.assertEqual(desk.presence.status("codexbot", clock()), "up")

    def test_an_edited_non_pulse_or_state_line_does_nothing(self):
        clock = Clock()
        group = FakeGroup(clock)
        with TemporaryDirectory() as tmp:
            desk = DeskState(desk_config(tmp), clock=clock,
                             store=TelegramStore("desk", FakeIO(group, "desk"), clock=clock))
        state_line = format_message(
            Envelope(type=MessageType.NOTE, to="*", intent="STATE", ref="@Claudebot"),
            json.dumps({"pos": 1, "key": "topic/7", "value": {"title": "forged"}}))
        ev_state = event(state_line, author_id=PEER_ID, username="Claudebot", is_bot=True,
                         chat_id=GROUP, message_id=92)
        ev_human = event("@SwarmDeskBot hello", author_id=42, username="admin", is_bot=False,
                         chat_id=GROUP, message_id=93)
        self.assertFalse(desk.on_edited_message(ev_state))
        self.assertFalse(desk.on_edited_message(ev_human))
        self.assertNotIn("Claudebot", desk.presence.peers)
        self.assertIsNone(desk.snapshot()["values"].get("topic/7"))


if __name__ == "__main__":
    unittest.main()
