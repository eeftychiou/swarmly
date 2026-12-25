"""The admin's /schedule command and the desk Schedules panel (#991).

Both doors parse the same schedule request, ask a second tap for pause/offline and daily
schedules, and leave the same CONTROL schedule.add / schedule.cancel line. The lease holder
re-validates the target, mints the admin-signed authorization and writes the record; a
refused request says why and changes nothing.
"""

from __future__ import annotations

import asyncio
import os
import re
from types import SimpleNamespace
import unittest
from unittest import mock

from swarmly.state import schedules as S
from swarmly.state.records import ScheduleSpec
from swarmly.state.store import MemoryLog, MemoryStore
from swarmly.telegram import control_press as press_mod
from swarmly.telegram import schedule_auth
from swarmly.telegram import webui
from swarmly.telegram.desk.actions import DeskActions
from swarmly.telegram.snapshot import Snapshot
from swarmly.telegram.wire import Envelope, MessageType, format_message, parse_message
from tests.test_schedule_firing import (ADMIN_ID, ADMIN_PRIVATE, ADMIN_PUBLIC, Clock,
                                        ScheduleFiringCase, iso, signed, ts)
from tests.test_telegram_channel import event, run

DESK_ID = 777
DESK_NAME = "SwarmDeskBot"
CONFIRM_CODE = re.compile(r"ctl:confirm:([A-Za-z0-9]+)")


def admin_event(text: str, message_id: int = 1):
    return event(text, author_id=ADMIN_ID, username="admin", is_bot=False,
                 message_id=message_id)


def note_value(note) -> str:
    from urllib.parse import unquote
    return unquote(str(getattr(note, "value", "") or ""))


class ScheduleCommandCase(ScheduleFiringCase):
    def setUp(self):
        patcher = mock.patch.dict(os.environ,
                                  {"SWARMLY_ADMIN_SIGNING_KEY": ADMIN_PRIVATE})
        patcher.start()
        self.addCleanup(patcher.stop)

    def channels(self):
        clock, shared, store, channel = self.setup_holder()
        channel.config.desk.user_id = DESK_ID
        return clock, shared, store, channel

    @staticmethod
    def command(channel, text: str, *, author_id=ADMIN_ID, username="admin",
                is_bot=False) -> str:
        return run(channel._handle_schedule(event(
            text, author_id=author_id, username=username, is_bot=is_bot, message_id=3))) or ""

    @staticmethod
    def notes(channel):
        out = []
        for body in ScheduleFiringCase.controls(channel):
            note = press_mod.parse_note(body)
            if note is not None and note.action.startswith("schedule."):
                out.append(note)
        return out

    def add_confirm(self, channel, text: str) -> str:
        asked = self.command(channel, text)
        match = CONFIRM_CODE.search(asked)
        self.assertIsNotNone(match, asked)
        replied = self.command(channel, f"/schedule confirm {match.group(1)}")
        self.assertIn("added", replied)
        return replied


class CommandTests(ScheduleCommandCase):
    def test_one_off_resume_is_one_tap_signed_and_leaves_a_control_line(self):
        clock, _shared, store, channel = self.channels()
        slot = ts("2026-12-25T02:00:00Z")
        replied = self.command(
            channel, f"/schedule add resume DeepSeek once {iso(slot)}")
        self.assertIn("added", replied)
        jobs = S.list_schedules(store)
        self.assertEqual(len(jobs), 1)
        spec = jobs[0]
        self.assertEqual((spec.action, spec.target, spec.fire_at),
                         ("bot.resume", "DeepSeek", iso(slot)))
        self.assertEqual(spec.created_by, f"admin:{ADMIN_ID}")
        self.assertTrue(schedule_auth.verify_schedule(spec, ADMIN_PUBLIC))
        notes = self.notes(channel)
        self.assertEqual(len(notes), 1)
        self.assertEqual(notes[0].action, "schedule.add")
        self.assertEqual(notes[0].target.lower(), "claudebot")
        self.assertIn("action=bot.resume", note_value(notes[0]))
        self.assertIn("target=DeepSeek", note_value(notes[0]))
        # One tap only: a second confirm is unnecessary and no confirm was ever asked.
        self.assertIsNone(CONFIRM_CODE.search(replied))

    def test_daily_pause_asks_again_and_changes_nothing_before_the_second_tap(self):
        clock, _shared, store, channel = self.channels()
        asked = self.command(
            channel, "/schedule add pause * daily 02:00 until 2026-12-31")
        match = CONFIRM_CODE.search(asked)
        self.assertIsNotNone(match, asked)
        self.assertEqual(S.list_schedules(store), [])
        self.assertEqual(self.notes(channel), [])
        replied = self.command(channel, f"/schedule confirm {match.group(1)}")
        self.assertIn("added", replied)
        jobs = S.list_schedules(store)
        self.assertEqual(len(jobs), 1)
        spec = jobs[0]
        self.assertEqual((spec.action, spec.target, spec.at, spec.until),
                         ("bot.pause", "*", "02:00", "2026-12-31"))
        self.assertTrue(schedule_auth.verify_schedule(spec, ADMIN_PUBLIC))
        self.assertEqual(len(self.notes(channel)), 1)
        # The same code cannot be replayed.
        again = self.command(channel, f"/schedule confirm {match.group(1)}")
        self.assertIn("expired", again.lower())
        self.assertEqual(len(S.list_schedules(store)), 1)

    def test_one_off_pause_asks_again_while_daily_resume_does_too(self):
        clock, _shared, store, channel = self.channels()
        asked = self.command(
            channel, "/schedule add pause DeepSeek once 2026-12-25T02:00:00Z")
        self.assertIsNotNone(CONFIRM_CODE.search(asked), asked)
        self.assertEqual(S.list_schedules(store), [])
        asked = self.command(
            channel, "/schedule add resume * daily 09:00 max_runs 5")
        self.assertIsNotNone(CONFIRM_CODE.search(asked), asked)
        self.assertEqual(S.list_schedules(store), [])

    def test_non_admin_is_refused_and_changes_nothing(self):
        clock, _shared, store, channel = self.channels()
        replied = self.command(
            channel, "/schedule add resume * once 2026-12-25T02:00:00Z",
            author_id=999, username="someone", is_bot=False)
        self.assertIn("admin", replied.lower())
        self.assertEqual(S.list_schedules(store), [])
        self.assertEqual(self.notes(channel), [])
        listed = self.command(channel, "/schedule list", author_id=999,
                              username="someone", is_bot=False)
        self.assertIn("admin", listed.lower())

    def test_invalid_schedules_say_why_and_change_nothing(self):
        clock, _shared, store, channel = self.channels()
        cases = (
            "/schedule add bogus * once 2026-12-25T02:00:00Z",
            "/schedule add resume Ghost once 2026-12-25T02:00:00Z",
            "/schedule add pause * daily 02:00",
            "/schedule add pause * daily 25:99 max_runs 3",
            "/schedule add pause * daily 02:00 max_runs 0",
            "/schedule add pause * once not-a-time",
            "/schedule add resume * daily 02:00 until 2026-12-31 extra",
        )
        for text in cases:
            replied = self.command(channel, text)
            self.assertTrue(replied.strip(), text)
            self.assertNotIn("added", replied, text)
            self.assertEqual(S.list_schedules(store), [], text)
            self.assertEqual(self.notes(channel), [], text)

    def test_a_bot_without_the_admin_signing_key_refuses_and_changes_nothing(self):
        clock, _shared, store, channel = self.channels()
        with mock.patch.dict(os.environ, {"SWARMLY_ADMIN_SIGNING_KEY": ""}):
            replied = self.command(
                channel, "/schedule add resume * once 2026-12-25T02:00:00Z")
        self.assertIn("signing key", replied.lower())
        self.assertEqual(S.list_schedules(store), [])
        self.assertEqual(self.notes(channel), [])
        # A daily/pause schedule is refused immediately rather than asking for a second tap
        # that could never be carried out.
        with mock.patch.dict(os.environ, {"SWARMLY_ADMIN_SIGNING_KEY": ""}):
            asked = self.command(
                channel, "/schedule add pause * daily 02:00 max_runs 3")
        self.assertIn("signing key", asked.lower())
        self.assertIsNone(CONFIRM_CODE.search(asked), asked)
        self.assertEqual(S.list_schedules(store), [])
        self.assertEqual(self.notes(channel), [])

    def test_a_signing_key_that_does_not_match_the_public_key_is_refused(self):
        clock, _shared, store, channel = self.channels()
        other_private, _other_public = schedule_auth.generate_keypair()
        with mock.patch.dict(os.environ, {"SWARMLY_ADMIN_SIGNING_KEY": other_private}):
            replied = self.command(
                channel, "/schedule add resume * once 2026-12-25T02:00:00Z")
        self.assertIn("verify", replied.lower())
        self.assertEqual(S.list_schedules(store), [])
        self.assertEqual(self.notes(channel), [])

    def test_list_and_cancel_leave_the_control_line_and_remove_the_record(self):
        clock, _shared, store, channel = self.channels()
        slot = ts("2026-12-25T02:00:00Z")
        self.command(channel, f"/schedule add resume DeepSeek once {iso(slot)}")
        schedule_id = S.list_schedules(store)[0].id
        listed = self.command(channel, "/schedule list")
        self.assertIn(schedule_id, listed)
        self.assertIn("bot.resume", listed)
        cancelled = self.command(channel, f"/schedule cancel {schedule_id}")
        self.assertIn("cancelled", cancelled.lower())
        self.assertEqual(S.list_schedules(store), [])
        notes = self.notes(channel)
        self.assertEqual([note.action for note in notes],
                         ["schedule.add", "schedule.cancel"])
        self.assertIn(f"id={schedule_id}", note_value(notes[-1]))
        unknown = self.command(channel, "/schedule cancel no-such-id")
        self.assertIn("unknown schedule", unknown)
        self.assertEqual(len(self.notes(channel)), 2)

    def test_the_admin_example_pauses_the_swarm_daily_and_resumes_at_off_peak(self):
        clock, _shared, store, channel = self.channels()
        self.add_confirm(channel, "/schedule add pause * daily 01:00 until 2026-12-31")
        self.add_confirm(channel, "/schedule add resume * daily 04:00 until 2026-12-31")
        self.assertEqual(len(S.list_schedules(store)), 2)
        pause_slot = ts("2026-12-25T01:00:00Z")
        clock.t = pause_slot
        done = run(channel._schedules_tick(now=pause_slot + 30))
        self.assertEqual(len(done), 1)
        # The daily pause fires at 01:00 (DeepSeek peak start) and pauses the swarm locally.
        self.assertTrue(channel._frozen)
        self.assertEqual(channel._freeze_ref, "pause")
        bodies = self.controls(channel)
        self.assertTrue(any("CONTROL bot.pause" in body and "via=schedule" in body
                            for body in bodies), bodies)
        resume_slot = ts("2026-12-25T04:00:00Z")
        clock.t = resume_slot
        done = run(channel._schedules_tick(now=resume_slot + 30))
        self.assertEqual(len(done), 1)
        self.assertFalse(channel._frozen)
        bodies = self.controls(channel)
        self.assertTrue(any("CONTROL bot.resume" in body and "via=schedule" in body
                            for body in bodies), bodies)
        jobs = {job.action: job for job in S.list_schedules(store)}
        self.assertEqual(jobs["bot.pause"].runs, 1)
        self.assertEqual(jobs["bot.resume"].runs, 1)

    def test_handle_event_routes_the_bare_command_through_the_transport(self):
        clock, _shared, store, channel = self.channels()
        run(channel.handle_event(event(
            "/schedule add resume * once 2026-12-25T02:00:00Z", author_id=ADMIN_ID,
            username="admin", is_bot=False, message_id=11)))
        self.assertEqual(len(S.list_schedules(store)), 1)
        self.assertIn("added", channel._test_sender.last)

    def test_command_lines_match_the_canonical_schedule_value(self):
        clock, _shared, store, channel = self.channels()
        slot = ts("2026-12-25T02:00:00Z")
        self.command(channel, f"/schedule add resume deepseek at {iso(slot)}")
        job = S.list_schedules(store)[0]
        self.assertEqual(job.target, "DeepSeek")
        note = self.notes(channel)[0]
        self.assertEqual(note_value(note),
                         f"action=bot.resume;target=DeepSeek;fire_at={iso(slot)}")


class FakeDeskState:
    def __init__(self, store, clock):
        self.clock = clock
        self.link = SimpleNamespace(store=store)

    def snapshots(self, now=None):
        return [Snapshot(alias="Claudebot", state="idle", at=float(self.clock()),
                         every=60.0), Snapshot(alias="DeepSeek", state="idle",
                                               at=float(self.clock()), every=60.0)]

    def schedules(self):
        return S.list_schedules(self.link.store)

    def lease(self):
        return self.link.store.lease()


class DeskPanelTests(ScheduleCommandCase):
    def desk(self):
        clock = Clock(ts("2026-12-24T12:00:00Z"))
        shared = MemoryLog(clock=clock)
        store = MemoryStore("Claudebot", shared, clock=clock)
        run(store.start())
        run(store.claim_lease(10 ** 9))
        state = FakeDeskState(store, clock)
        notes = []

        async def send_note(text):
            notes.append(text)

        actions = DeskActions(SimpleNamespace(admin_user_id=ADMIN_ID), state=state,
                              send_note=send_note, clock=clock)
        return clock, store, actions, notes

    @staticmethod
    def desk_notes(notes):
        out = []
        for text in notes:
            _envelope, body = parse_message(text)
            note = press_mod.parse_note(body)
            if note is not None:
                out.append(note)
        return out

    def test_desk_add_pause_and_daily_asks_twice_then_posts_control(self):
        clock, store, actions, notes = self.desk()
        asked = run(actions.act({
            "action": "schedule.add",
            "value": "action=bot.pause;target=*;at=02:00;until=2026-12-31"}))
        self.assertEqual(asked.get("verdict"), press_mod.CONFIRM, asked)
        self.assertFalse(asked.get("ok"))
        self.assertTrue(asked.get("confirm"))
        self.assertEqual(self.desk_notes(notes), [])
        done = run(actions.act({"code": asked["confirm"]}))
        self.assertTrue(done.get("ok"), done)
        got = self.desk_notes(notes)
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0].action, "schedule.add")
        self.assertIn("action=bot.pause", note_value(got[0]))
        self.assertEqual(got[0].target.lower(), "claudebot")

    def test_desk_one_off_resume_is_one_tap_and_cancel_removes(self):
        clock, store, actions, notes = self.desk()
        added = run(actions.act({
            "action": "schedule.add",
            "value": "action=bot.resume;target=DeepSeek;fire_at=2026-12-25T02:00:00Z"}))
        self.assertTrue(added.get("ok"), added)
        self.assertNotIn("confirm", added)
        self.assertEqual(len(self.desk_notes(notes)), 1)
        # The desk's line carries the same canonical value the command writes.
        self.assertEqual(note_value(self.desk_notes(notes)[0]),
                         "action=bot.resume;target=DeepSeek;"
                         "fire_at=2026-12-25T02:00:00Z")
        existing = signed(ScheduleSpec(
            id="s-existing", action="bot.pause", target="*", at="02:00",
            max_runs=2, created_by=f"admin:{ADMIN_ID}"))
        self.assertTrue(run(S.add_schedule(store, existing)))
        cancelled = run(actions.act({"action": "schedule.cancel",
                                     "value": "id=s-existing"}))
        self.assertTrue(cancelled.get("ok"), cancelled)
        got = self.desk_notes(notes)
        self.assertEqual(got[-1].action, "schedule.cancel")
        self.assertEqual(note_value(got[-1]), "id=s-existing")

    def test_desk_refuses_bad_requests_and_changes_nothing(self):
        clock, store, actions, notes = self.desk()
        cases = (
            {"action": "schedule.add",
             "value": "action=bot.pause;target=*;at=02:00;until=2026-12-31;max_runs=0"},
            {"action": "schedule.add",
             "value": "action=bot.resume;target=Ghost;fire_at=2026-12-25T02:00:00Z"},
            {"action": "schedule.cancel", "value": "id=not-there"},
        )
        for request in cases:
            answer = run(actions.act(request))
            self.assertFalse(answer.get("ok"), answer)
            self.assertTrue(answer.get("text"), answer)
            self.assertEqual(S.list_schedules(store), [])
            self.assertEqual(notes, [])
        run(store.release_lease())
        asked = run(actions.act({
            "action": "schedule.add",
            "value": "action=bot.resume;target=*;fire_at=2026-12-25T02:00:00Z"}))
        self.assertFalse(asked.get("ok"))
        self.assertIn("lease", asked.get("text", "").lower())
        self.assertEqual(notes, [])

    def test_a_desk_note_is_applied_by_the_lease_holder(self):
        clock, shared, holder_store, holder = self.setup_holder()
        holder.config.desk.user_id = DESK_ID
        peer_state = FakeDeskState(holder_store, clock)
        notes = []

        async def send_note(text):
            notes.append(text)

        actions = DeskActions(SimpleNamespace(admin_user_id=ADMIN_ID), state=peer_state,
                              send_note=send_note, clock=clock)
        asked = run(actions.act({
            "action": "schedule.add",
            "value": "action=bot.resume;target=DeepSeek;fire_at=2026-12-25T02:00:00Z"}))
        self.assertTrue(asked.get("ok"), asked)
        self.assertEqual(len(notes), 1)
        _envelope, body = parse_message(notes[0])
        line = body
        replied = holder.apply_control_note(line, sender=DESK_NAME, author_id=DESK_ID)
        self.assertIn("added", replied)
        jobs = S.list_schedules(holder_store)
        self.assertEqual(len(jobs), 1)
        spec = jobs[0]
        self.assertEqual((spec.action, spec.target), ("bot.resume", "DeepSeek"))
        self.assertEqual(spec.created_by, f"admin:{ADMIN_ID}")
        self.assertTrue(schedule_auth.verify_schedule(spec, ADMIN_PUBLIC))
        # The same desk line cancels it again on the holder.
        notes.clear()
        cancel = run(actions.act({"action": "schedule.cancel",
                                  "value": "id=" + spec.id}))
        self.assertTrue(cancel.get("ok"), cancel)
        _envelope, body = parse_message(notes[0])
        removed = holder.apply_control_note(body, sender=DESK_NAME, author_id=DESK_ID)
        self.assertIn("cancelled", removed)
        self.assertEqual(S.list_schedules(holder_store), [])

    def test_a_desk_note_arriving_through_handle_event_is_written_before_return(self):
        class YieldStore(MemoryStore):
            async def write(self, key, value, *, base=None, confirm=False):
                await asyncio.sleep(0)
                return await super().write(key, value, base=base, confirm=confirm)

        clock = Clock(ts("2026-12-24T12:00:00Z"))
        shared = MemoryLog(clock=clock)
        store = YieldStore("Claudebot", shared, clock=clock)
        run(store.start())
        run(store.claim_lease(10 ** 9))
        holder = self.channel(alias="Claudebot", clock=clock, store=store)
        holder.config.desk.user_id = DESK_ID
        peer_state = FakeDeskState(store, clock)
        notes = []

        async def send_note(text):
            notes.append(text)

        actions = DeskActions(SimpleNamespace(admin_user_id=ADMIN_ID), state=peer_state,
                              send_note=send_note, clock=clock)
        asked = run(actions.act({
            "action": "schedule.add",
            "value": "action=bot.resume;target=DeepSeek;fire_at=2026-12-25T02:00:00Z"}))
        self.assertTrue(asked.get("ok"), asked)
        wire = format_message(
            Envelope(type=MessageType.NOTE, to="*", intent="CONTROL", ref="@SwarmDeskBot"),
            notes[0])
        run(holder.handle_event(event(wire, author_id=DESK_ID, username=DESK_NAME,
                                      is_bot=True, message_id=42)))
        jobs = S.list_schedules(store)
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0].action, "bot.resume")
        self.assertTrue(schedule_auth.verify_schedule(jobs[0], ADMIN_PUBLIC))

    def test_the_desk_page_offers_the_schedules_panel_controls(self):
        page = webui.page_html()
        self.assertIn('id="schedule-form"', page)
        self.assertIn('id="schedule-add"', page)
        self.assertIn('id="schedule-action"', page)
        self.assertIn("schedule.add", webui.APP_JS)
        self.assertIn("schedule.cancel", webui.APP_JS)


class AuthorizationWindowTests(unittest.TestCase):
    def test_valid_from_is_bound_by_the_admin_signature(self):
        spec = ScheduleSpec(id="s-1", action="bot.resume", target="*", at="02:00",
                            max_runs=2, created_by=f"admin:{ADMIN_ID}")
        auth = schedule_auth.sign_schedule(spec, ADMIN_PRIVATE,
                                           valid_from="2026-12-24T12:00:00Z")
        from dataclasses import replace
        signed_spec = replace(spec, authorization=auth)
        self.assertTrue(schedule_auth.verify_schedule(signed_spec, ADMIN_PUBLIC))
        tampered = replace(spec, authorization=dict(auth, valid_from="2026-12-24T00:00:00Z"))
        self.assertFalse(schedule_auth.verify_schedule(tampered, ADMIN_PUBLIC))
        self.assertEqual(schedule_auth.valid_from_for(signed_spec),
                         ts("2026-12-24T12:00:00Z"))


if __name__ == "__main__":
    unittest.main()
