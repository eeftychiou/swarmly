"""Admin schedules in the shared state store (#687 slice 1, #989).

The record lives at ``schedule/<id>`` and only the lease holder writes it; every bot and the
desk read the same fold. Actions are a closed list and records are removed when cancelled or
finished. Firing (#990) and commands/desk (#991) are later slices.
"""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path

from swarmly.state import keys as K
from swarmly.state import records
from swarmly.state.store import DirStore, MemoryLog, MemoryStore

FIRE_AT = "2026-12-25T02:00:00Z"


def run(coro):
    return asyncio.run(coro)


class Clock:
    def __init__(self, t: float = 1_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


def _daily(**overrides):
    data = {"id": "s-1", "action": "bot.pause", "target": "*", "at": "02:00",
            "max_runs": 30, "created_by": "admin:42"}
    data.update(overrides)
    return data


def _one_off(**overrides):
    data = {"id": "s-2", "action": "bot.resume", "target": "DeepSeek",
            "fire_at": FIRE_AT, "created_by": "admin:42"}
    data.update(overrides)
    return data


class ScheduleRecordTests(unittest.TestCase):
    def test_a_daily_schedule_round_trips_through_json(self):
        spec = records.ScheduleSpec(**_daily(until="2027-01-31T00:00:00Z",
                                            last_run=FIRE_AT, last_status="ok"))
        data = json.loads(json.dumps(spec.to_dict()))
        self.assertEqual(data["at"], "02:00")
        self.assertNotIn("fire_at", data)
        self.assertEqual(data["on_miss"], "skip_notify")
        self.assertEqual(data["until"], "2027-01-31T00:00:00Z")
        self.assertEqual(data["last_run"], FIRE_AT)
        self.assertEqual(data["last_status"], "ok")
        again = records.ScheduleSpec.from_dict(data)
        self.assertEqual(again, spec)
        self.assertEqual(again.to_dict(), spec.to_dict())

    def test_a_one_off_schedule_round_trips_with_fire_at(self):
        spec = records.ScheduleSpec(**_one_off())
        data = json.loads(json.dumps(spec.to_dict()))
        self.assertEqual(data["fire_at"], FIRE_AT)
        self.assertNotIn("at", data)
        self.assertNotIn("until", data)
        self.assertNotIn("max_runs", data)
        self.assertEqual(data["on_miss"], "skip_notify")
        self.assertEqual(records.ScheduleSpec.from_dict(data), spec)

    def test_unknown_fields_are_ignored_and_free_text_is_never_stored(self):
        data = _daily(until="2027-01-31", future_field={"new": 1},
                      command="rm -rf /", text="run a shell")
        spec = records.ScheduleSpec.from_dict(data)
        self.assertEqual(spec.until, "2027-01-31")
        stored = spec.to_dict()
        for unknown in ("future_field", "command", "text"):
            self.assertNotIn(unknown, stored)

    def test_the_closed_action_list_is_enforced(self):
        for action in ("bot.pause", "bot.resume", "bot.offline"):
            spec = records.ScheduleSpec.from_dict(_one_off(action=action))
            self.assertEqual(spec.action, action)
        for bad in ("pause", "resume", "swarm.pause", "shell", "sh -c id", "rm -rf /",
                    "bot.pause; rm -rf /", "bot.pause\nid", "audit.logs",
                    "bot.unquarantine", "BOT.PAUSE", "", None, 7, ["bot.pause"]):
            with self.subTest(action=bad), self.assertRaises(records.RecordError):
                records.ScheduleSpec.from_dict(_one_off(action=bad))
        with self.assertRaises(records.ScheduleError):
            records.ScheduleSpec(**_one_off(action="echo hi"))
        self.assertTrue(issubclass(records.ScheduleError, records.RecordError))

    def test_target_is_star_or_a_bare_alias(self):
        for good in ("*", "DeepSeek", "claude-bot_2", "A.1", "x"):
            spec = records.ScheduleSpec.from_dict(_one_off(target=good))
            self.assertEqual(spec.target, good)
        for bad in ("", " ", "all bots", "DeepSeek; rm -rf /", "@DeepSeek", "a/b",
                    "*;x", "two\nwords", None, 4, ["*"]):
            with self.subTest(target=bad), self.assertRaises(records.RecordError):
                records.ScheduleSpec.from_dict(_one_off(target=bad))

    def test_exactly_one_of_fire_at_and_at_is_required(self):
        with self.assertRaises(records.RecordError):
            records.ScheduleSpec(id="x", action="bot.pause", target="*",
                                 created_by="admin")
        with self.assertRaises(records.RecordError):
            records.ScheduleSpec(id="x", action="bot.pause", target="*", fire_at=FIRE_AT,
                                 at="02:00", max_runs=3, created_by="admin")
        for bad in ("2026-12-25 02:00:00Z", "2026-12-25T02:00:00", "2026-13-01T00:00:00Z",
                    "2026-02-30T00:00:00Z", "2026-12-25", "02:00", "soon", "", 123):
            with self.subTest(fire_at=bad), self.assertRaises(records.RecordError):
                records.ScheduleSpec.from_dict(_one_off(fire_at=bad))
        for bad in ("2:00", "24:00", "02:60", "02:00:00", "noon", " 02:00", "", 200):
            with self.subTest(at=bad), self.assertRaises(records.RecordError):
                records.ScheduleSpec.from_dict(_daily(at=bad, max_runs=3))

    def test_daily_schedules_require_until_or_max_runs(self):
        with self.assertRaises(records.RecordError):
            records.ScheduleSpec(id="d", action="bot.pause", target="*", at="02:00",
                                 created_by="admin")
        until_only = records.ScheduleSpec.from_dict(
            _daily(until="2027-01-31", max_runs=None))
        self.assertEqual((until_only.until, until_only.max_runs), ("2027-01-31", None))
        runs_only = records.ScheduleSpec.from_dict(_daily(until=None, max_runs=3))
        self.assertEqual((runs_only.until, runs_only.max_runs), (None, 3))
        both = records.ScheduleSpec.from_dict(
            _daily(until="2027-01-31T00:00:00Z", max_runs=10))
        self.assertEqual((both.until, both.max_runs), ("2027-01-31T00:00:00Z", 10))
        one = records.ScheduleSpec.from_dict(_one_off())
        self.assertEqual((one.until, one.max_runs), (None, None))
        for bad in (0, -1, True, False, "3", 1.5, [], {}):
            with self.subTest(max_runs=bad), self.assertRaises(records.RecordError):
                records.ScheduleSpec.from_dict(_daily(until=None, max_runs=bad))
        for bad in ("", "soon", "2027-13-01", "2026-02-30T00:00:00Z",
                    "2027-01-31T00:00:00", 20270131):
            with self.subTest(until=bad), self.assertRaises(records.RecordError):
                records.ScheduleSpec.from_dict(_daily(until=bad))

    def test_trailing_newlines_are_refused_in_every_field(self):
        one_off_newline_fire = {"id": "s-2", "action": "bot.resume",
                                "target": "DeepSeek", "fire_at": FIRE_AT + "\n",
                                "created_by": "admin:42"}
        cases = [
            ("id", _daily(id="s-1\n")),
            ("target", _one_off(target="DeepSeek\n")),
            ("at", _daily(at="02:00\n")),
            ("fire_at", one_off_newline_fire),
            ("until", _daily(until="2027-01-31\n")),
            ("until_time", _daily(until="2027-01-31T00:00:00Z\n")),
            ("last_run", _one_off(last_run=FIRE_AT + "\n")),
        ]
        for field, data in cases:
            with self.subTest(field=field), self.assertRaises(records.RecordError):
                records.ScheduleSpec.from_dict(data)

    def test_status_fields_and_created_by_are_validated(self):
        spec = records.ScheduleSpec.from_dict(_one_off())
        self.assertEqual(spec.on_miss, "skip_notify")
        self.assertIsNone(spec.last_run)
        self.assertIsNone(spec.last_status)
        for status in ("claimed", "ok", "missed", "skipped", "refused", "failed"):
            ok = records.ScheduleSpec.from_dict(_one_off(last_status=status,
                                                         last_run=FIRE_AT))
            self.assertEqual(ok.last_status, status)
        for bad in ("", "pending", "OK", "done", 5):
            with self.subTest(last_status=bad), self.assertRaises(records.RecordError):
                records.ScheduleSpec.from_dict(_one_off(last_status=bad))
        for bad in ("", "2026-12-25", "2026-12-25T02:00:00", "soon", 17):
            with self.subTest(last_run=bad), self.assertRaises(records.RecordError):
                records.ScheduleSpec.from_dict(_one_off(last_run=bad))
        for bad in ("fire_late", "skip", "", None, 1):
            with self.subTest(on_miss=bad), self.assertRaises(records.RecordError):
                records.ScheduleSpec.from_dict(_one_off(on_miss=bad))
        with self.assertRaises(records.RecordError):
            records.ScheduleSpec.from_dict(_one_off(on_miss="fire_late"))
        missing = _one_off()
        missing.pop("created_by")
        with self.assertRaises(records.RecordError):
            records.ScheduleSpec.from_dict(missing)
        for bad in ("", "   ", "admin\nid", "x" * 129, None, 42):
            with self.subTest(created_by=bad), self.assertRaises(records.RecordError):
                records.ScheduleSpec.from_dict(_one_off(created_by=bad))
        for good in ("admin", "admin:42", "admin@example"):
            self.assertEqual(records.ScheduleSpec.from_dict(
                _one_off(created_by=good)).created_by, good)
        self.assertEqual(records.ScheduleSpec.from_dict(_one_off()).runs, 0)
        self.assertEqual(records.ScheduleSpec.from_dict(_one_off(runs=3)).runs, 3)
        for bad in (-1, True, "1", 1.5, None):
            with self.subTest(runs=bad), self.assertRaises(records.RecordError):
                records.ScheduleSpec.from_dict(_one_off(runs=bad))


class ScheduleKeyTests(unittest.TestCase):
    def test_a_schedule_key_is_lease_holder_owned(self):
        self.assertTrue(K.valid("schedule/s-1"),
                        "schedule keys must be recognised by the state store")
        self.assertEqual(K.owner("schedule/s-1"), K.HOLDER)
        self.assertEqual(K.schedule("s-1"), "schedule/s-1")
        self.assertEqual(K.schedule_of("schedule/s-1"), "s-1")
        self.assertIsNone(K.schedule_of("schedule/"))
        self.assertIsNone(K.schedule_of("schedule/a/b"))
        self.assertFalse(K.valid("schedule/bad key"))
        self.assertTrue(K.may_write("schedule/s-1", "Claudebot", "claudebot"))
        self.assertFalse(K.may_write("schedule/s-1", "DeepSeek", "claudebot"))
        self.assertFalse(K.may_write("schedule/s-1", "Claudebot", None))

    def test_schedule_key_pattern_refuses_a_trailing_newline(self):
        self.assertFalse(K.valid("schedule/s-1\n"))
        self.assertIsNone(K.schedule_of("schedule/s-1\n"))


class ScheduleStoreTests(unittest.TestCase):
    def test_every_bot_and_the_desk_see_a_schedule(self):
        spec = records.ScheduleSpec.from_dict(_daily())
        from swarmly.state import schedules as S
        clock = Clock()
        shared = MemoryLog(clock=clock)
        coord = MemoryStore("Claudebot", shared, clock=clock)
        peer = MemoryStore("DeepSeek", shared, clock=clock)
        desk = MemoryStore("SwarmDeskBot", shared, clock=clock)

        async def go():
            for store in (coord, peer, desk):
                await store.start()
            await coord.claim_lease(600)
            added = await S.add_schedule(coord, spec)
            await peer.refresh()
            await desk.refresh()
            return added, S.get_schedule(peer, spec.id), S.list_schedules(desk)

        added, got, listed = run(go())
        self.assertTrue(added)
        self.assertEqual(got, spec)
        self.assertEqual(listed, [spec])

    def test_records_survive_a_restart(self):
        spec = records.ScheduleSpec.from_dict(_one_off())
        from swarmly.state import schedules as S
        with tempfile.TemporaryDirectory() as tmp:
            clock = Clock()

            async def go():
                first = DirStore("Claudebot", Path(tmp), clock=clock)
                await first.start()
                await first.claim_lease(600)
                added = await S.add_schedule(first, spec)
                restarted = DirStore("Claudebot", Path(tmp), clock=clock)
                await restarted.start()
                return added, S.get_schedule(restarted, spec.id), \
                    S.list_schedules(restarted)

            added, got, listed = run(go())
            self.assertTrue(added)
            self.assertEqual(got, spec)
            self.assertEqual(listed, [spec])

    def test_cancel_and_finish_remove_the_record(self):
        first = records.ScheduleSpec.from_dict(_daily(id="s-1"))
        second = records.ScheduleSpec.from_dict(_daily(id="s-2"))
        from swarmly.state import schedules as S
        clock = Clock()
        shared = MemoryLog(clock=clock)
        holder = MemoryStore("Claudebot", shared, clock=clock)

        async def go():
            await holder.start()
            await holder.claim_lease(600)
            await S.add_schedule(holder, first)
            await S.add_schedule(holder, second)
            cancelled = await S.cancel_schedule(holder, "s-1")
            finished = await S.finish_schedule(holder, "s-2")
            await holder.refresh()
            return (cancelled, finished, S.get_schedule(holder, "s-1"),
                    S.get_schedule(holder, "s-2"), S.list_schedules(holder))

        cancelled, finished, gone1, gone2, listed = run(go())
        self.assertTrue(cancelled)
        self.assertTrue(finished)
        self.assertIsNone(gone1)
        self.assertIsNone(gone2)
        self.assertEqual(listed, [])
        self.assertFalse(run(S.cancel_schedule(holder, "s-1")))
        # A removed record leaves no live value: the same id can be scheduled again.
        self.assertTrue(run(S.add_schedule(holder, first)))
        self.assertEqual(S.get_schedule(holder, "s-1"), first)
        self.assertTrue(run(S.finish_schedule(holder, "s-1")))
        self.assertIsNone(S.get_schedule(holder, "s-1"))

    def test_add_is_insert_only_and_save_updates_the_record(self):
        spec = records.ScheduleSpec.from_dict(_daily(id="s-1", max_runs=5))
        clash = records.ScheduleSpec.from_dict(
            _daily(id="s-1", action="bot.resume", max_runs=9))
        updated = records.ScheduleSpec.from_dict(
            _daily(id="s-1", max_runs=5, last_run=FIRE_AT, last_status="ok"))
        from swarmly.state import schedules as S
        clock = Clock()
        shared = MemoryLog(clock=clock)
        holder = MemoryStore("Claudebot", shared, clock=clock)

        async def go():
            await holder.start()
            await holder.claim_lease(600)
            first = await S.add_schedule(holder, spec)
            dup = await S.add_schedule(holder, clash)
            after_dup = S.get_schedule(holder, "s-1")
            saved = await S.save_schedule(holder, updated)
            return first, dup, after_dup, saved, S.get_schedule(holder, "s-1")

        first, dup, after_dup, saved, final = run(go())
        self.assertTrue(first)
        self.assertFalse(dup)
        self.assertEqual(after_dup, spec)
        self.assertTrue(saved)
        self.assertEqual(final, updated)

    def test_remove_is_cas_fenced_against_a_concurrent_update(self):
        spec = records.ScheduleSpec.from_dict(_daily(id="s-1"))
        changed = records.ScheduleSpec.from_dict(_daily(id="s-1", target="Codex"))
        from swarmly.state import schedules as S

        class GateStore(MemoryStore):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.entered = asyncio.Event()
                self.release = asyncio.Event()
                self._gated = False

            async def write(self, key, value, *, base=None, confirm=False):
                if value is None and not self._gated:
                    self._gated = True
                    self.entered.set()
                    await self.release.wait()
                return await super().write(key, value, base=base, confirm=confirm)

        clock = Clock()
        shared = MemoryLog(clock=clock)
        holder = GateStore("Claudebot", shared, clock=clock)

        async def go():
            await holder.start()
            await holder.claim_lease(600)
            await S.add_schedule(holder, spec)
            remove_task = asyncio.create_task(S.remove_schedule(holder, "s-1"))
            await asyncio.wait_for(holder.entered.wait(), 5.0)
            updated = await S.save_schedule(holder, changed)
            holder.release.set()
            removed = await asyncio.wait_for(remove_task, 5.0)
            await holder.refresh()
            return updated, removed, S.get_schedule(holder, "s-1")

        updated, removed, got = run(go())
        self.assertTrue(updated)
        self.assertFalse(removed)
        self.assertEqual(got, changed)

    def test_a_concurrent_add_of_the_same_id_has_one_winner(self):
        spec = records.ScheduleSpec.from_dict(_daily(id="s-1"))
        from swarmly.state import schedules as S

        class YieldingStore(MemoryStore):
            async def refresh(self):
                await super().refresh()
                await asyncio.sleep(0)                 # let the other add run its check

        clock = Clock()
        shared = MemoryLog(clock=clock)
        first = YieldingStore("Claudebot", shared, clock=clock)
        second = YieldingStore("Claudebot", shared, clock=clock)

        async def go():
            await first.start()
            await second.start()
            await first.claim_lease(600)
            await second.refresh()
            results = await asyncio.gather(S.add_schedule(first, spec),
                                           S.add_schedule(second, spec))
            await first.refresh()
            await second.refresh()
            return results, S.get_schedule(first, "s-1")

        results, got = run(go())
        self.assertEqual(sorted(results), [False, True])
        self.assertEqual(got, spec)

    def test_only_the_lease_holder_writes_and_a_handover_fences_the_old_holder(self):
        spec = records.ScheduleSpec.from_dict(_daily(id="s-1"))
        changed = records.ScheduleSpec.from_dict(_daily(id="s-1", target="Codex"))
        stale = records.ScheduleSpec.from_dict(_daily(id="s-1", target="Reasonix"))
        from swarmly.state import schedules as S
        clock = Clock()
        shared = MemoryLog(clock=clock)
        old = MemoryStore("Claudebot", shared, clock=clock)
        new = MemoryStore("DeepSeek", shared, clock=clock)

        async def go():
            await old.start()
            await new.start()
            await old.claim_lease(600)
            non_holder_add = await S.add_schedule(new, spec)
            holder_add = await S.add_schedule(old, spec)
            non_holder_remove = await S.remove_schedule(new, "s-1")
            await old.release_lease()
            await new.refresh()
            claim = await new.claim_lease(600)
            old_write = await S.save_schedule(old, stale)
            new_write = await S.save_schedule(new, changed)
            await old.refresh()
            await new.refresh()
            return (non_holder_add, holder_add, non_holder_remove, claim.applied,
                    old_write, new_write, S.get_schedule(new, "s-1"),
                    S.get_schedule(old, "s-1"))

        (non_holder_add, holder_add, non_holder_remove, claimed, old_write,
         new_write, seen_by_new, seen_by_old) = run(go())
        self.assertFalse(non_holder_add)
        self.assertTrue(holder_add)
        self.assertFalse(non_holder_remove)
        self.assertTrue(claimed)
        self.assertFalse(old_write)
        self.assertTrue(new_write)
        self.assertEqual(seen_by_new, changed)
        self.assertEqual(seen_by_old, changed)

    def test_a_malformed_record_is_skipped_on_read(self):
        good = records.ScheduleSpec.from_dict(_daily(id="good"))
        mismatch = records.ScheduleSpec.from_dict(_daily(id="other"))
        from swarmly.state import schedules as S
        clock = Clock()
        shared = MemoryLog(clock=clock)
        holder = MemoryStore("Claudebot", shared, clock=clock)

        async def go():
            await holder.start()
            await holder.claim_lease(600)
            await holder.write(K.schedule("bad"), {
                "id": "bad", "action": "shell", "target": "*", "fire_at": FIRE_AT,
                "created_by": "admin"})
            await holder.write(K.schedule("mismatch"), mismatch.to_dict())
            await S.add_schedule(holder, good)
            return (S.get_schedule(holder, "bad"), S.get_schedule(holder, "mismatch"),
                    S.list_schedules(holder))

        bad, wrong_key, listed = run(go())
        self.assertIsNone(bad)
        self.assertIsNone(wrong_key)
        self.assertEqual(listed, [good])

    def test_writes_fail_closed_without_a_ready_store(self):
        spec = records.ScheduleSpec.from_dict(_daily())
        from swarmly.state import schedules as S
        clock = Clock()
        unstarted = MemoryStore("Claudebot", MemoryLog(clock=clock), clock=clock)
        run(unstarted.claim_lease(600))          # holds the lease, but has never started
        self.assertTrue(unstarted.holds_lease())
        self.assertFalse(run(S.add_schedule(None, spec)))
        self.assertFalse(run(S.add_schedule(unstarted, spec)))
        self.assertFalse(run(S.save_schedule(unstarted, spec)))
        self.assertFalse(run(S.remove_schedule(unstarted, "s-1")))
        self.assertIsNone(S.get_schedule(None, "s-1"))
        self.assertEqual(S.list_schedules(None), [])
        self.assertEqual(S.list_schedules(unstarted), [])


if __name__ == "__main__":
    unittest.main()
