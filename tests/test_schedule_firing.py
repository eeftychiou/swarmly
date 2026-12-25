"""Lease holder fires admin schedules (#687 slice 2, #990).

Acceptance: the StoreLease holder claims each due slot once before acting, through the
CONTROL path; a 5-minute grace window then skips and tells the admin in the control topic;
a daily schedule moves to the next day; at fire time the target alias, the admin creator and
the lease are re-checked; /status and the dashboard show the schedules read-only.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import datetime, timezone
import unittest

from swarmly.state import keys as K
from swarmly.state import schedules as S
from swarmly.state.records import ScheduleSpec
from swarmly.state.store import MemoryLog, MemoryStore
from swarmly.telegram import control_press as press_mod
from swarmly.telegram import schedule_auth
from swarmly.telegram import schedule_runner as runner
from swarmly.telegram.wire import parse_message
from tests.test_telegram_channel import ADMIN_ID, GROUP, make_channel, make_config, run

CONTROL_TOPIC = 777
ADMIN_PRIVATE, ADMIN_PUBLIC = schedule_auth.generate_keypair()


def signed(spec, *, valid_from="2026-12-24T12:00:00Z"):
    authorization = schedule_auth.sign_schedule(spec, ADMIN_PRIVATE, valid_from=valid_from)
    assert authorization is not None
    return replace(spec, authorization=authorization)


def ts(text: str) -> float:
    return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(
        tzinfo=timezone.utc).timestamp()


def iso(moment: float) -> str:
    return datetime.fromtimestamp(float(moment), tz=timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ")


class Clock:
    def __init__(self, moment: float = 0.0) -> None:
        self.t = float(moment)

    def __call__(self) -> float:
        return self.t


class ScheduleFiringCase(unittest.TestCase):
    def channel(self, *, alias="Claudebot", admin_id=ADMIN_ID, peers=None, clock=None,
                store=None, public_key=ADMIN_PUBLIC):
        peers = dict(peers if peers is not None else {
            "DeepSeek": "DeepSeekBot", "Antigravity": "AntigravityBot"})
        extra = {"security": {"admin_public_key": public_key}} if public_key is not None else {}
        cfg = make_config(
            agent={"alias": alias, "name": f"{alias}Bot", "admin_user_id": admin_id,
                   "role": "coordinator"},
            peers=peers,
            state={"backend": "telegram"},
            control={"chat_id": GROUP, "topic_id": CONTROL_TOPIC},
            **extra,
        )
        channel = make_channel(cfg, clock=clock)
        channel.presence_clock = clock
        channel._lease_clock = clock
        channel._wall = clock
        channel.state_link.store = store
        calls = []

        async def spy(text, *args, **kwargs):
            calls.append((text, args, kwargs))
            return await original(text, *args, **kwargs)

        original = channel.send
        channel.send = spy
        channel._schedule_calls = calls
        return channel

    def setup_holder(self, *, alias="Claudebot", admin_id=ADMIN_ID, peers=None,
                     clock=None, public_key=ADMIN_PUBLIC):
        clock = clock or Clock(ts("2026-12-24T12:00:00Z"))
        shared = MemoryLog(clock=clock)
        store = MemoryStore(alias, shared, clock=clock)
        run(store.start())
        run(store.claim_lease(10 ** 9))
        channel = self.channel(alias=alias, admin_id=admin_id, peers=peers, clock=clock,
                               store=store, public_key=public_key)
        return clock, shared, store, channel

    @staticmethod
    def controls(channel):
        bodies = []
        for text, _args, _kwargs in channel._schedule_calls:
            if "CONTROL " in text:
                try:
                    _envelope, body = parse_message(text)
                except Exception:                  # noqa: BLE001 - keep the raw text
                    body = text
                bodies.append(body)
        return bodies

    @staticmethod
    def notices(channel):
        return [(text, kwargs) for text, _args, kwargs in channel._schedule_calls
                if kwargs.get("chat_id") == GROUP
                and (kwargs.get("thread_id") == CONTROL_TOPIC
                     or kwargs.get("message_thread_id") == CONTROL_TOPIC)]


class ScheduleAuthorizationTests(unittest.TestCase):
    def test_a_signed_authorization_binds_every_immutable_field(self):
        slot = ts("2026-12-25T02:00:00Z")
        base = ScheduleSpec(id="s-1", action="bot.resume", target="DeepSeek",
                            at="02:00", max_runs=7, created_by=f"admin:{ADMIN_ID}")
        authorization = schedule_auth.sign_schedule(base, ADMIN_PRIVATE)
        self.assertIsNotNone(authorization)
        spec = replace(base, authorization=authorization)
        self.assertTrue(schedule_auth.verify_schedule(spec, ADMIN_PUBLIC))
        self.assertFalse(schedule_auth.verify_schedule(base, ADMIN_PUBLIC))
        self.assertFalse(schedule_auth.verify_schedule(spec, ""))
        other_private, other_public = schedule_auth.generate_keypair()
        self.assertFalse(schedule_auth.verify_schedule(spec, other_public))
        wrong = replace(base, authorization=schedule_auth.sign_schedule(base, other_private))
        self.assertFalse(schedule_auth.verify_schedule(wrong, ADMIN_PUBLIC))
        for field, changes in (
                ("id", {"id": "s-2"}),
                ("action", {"action": "bot.pause"}),
                ("target", {"target": "*"}),
                ("fire_at", {"at": None, "fire_at": iso(slot)}),
                ("until", {"until": "2027-01-01"}),
                ("max_runs", {"max_runs": 8}),
                ("created_by", {"created_by": "admin:999"})):
            tampered = replace(spec, **changes)
            self.assertFalse(schedule_auth.verify_schedule(tampered, ADMIN_PUBLIC), field)
        claimed = replace(spec, last_run=iso(slot), last_status="ok", runs=2)
        self.assertTrue(schedule_auth.verify_schedule(claimed, ADMIN_PUBLIC))
        reloaded = ScheduleSpec.from_dict(json.loads(json.dumps(claimed.to_dict())))
        self.assertTrue(schedule_auth.verify_schedule(reloaded, ADMIN_PUBLIC))
        for bad in (dict(authorization, kind="other"),
                    dict(authorization, schema=2),
                    dict(authorization, schema=True),
                    dict(authorization, signature="ed25519:AAAA"),
                    dict(authorization, signature=""),
                    dict(authorization, id="s-2"),
                    dict(authorization, action="bot.pause"),
                    dict(authorization, target="*"),
                    dict(authorization, max_runs=8),
                    dict(authorization, created_by="admin:999")):
            self.assertFalse(schedule_auth.verify_schedule(
                replace(base, authorization=bad), ADMIN_PUBLIC), bad)


class FiringTests(ScheduleFiringCase):
    def test_a_due_one_off_fires_through_the_control_path_with_a_claim(self):
        clock, _shared, store, channel = self.setup_holder()
        slot = ts("2026-12-25T02:00:00Z")
        spec = signed(ScheduleSpec(id="s-1", action="bot.pause", target="DeepSeek",
                            fire_at=iso(slot), created_by=f"admin:{ADMIN_ID}"))
        run(S.add_schedule(store, spec))
        clock.t = slot
        done = run(channel._schedules_tick(now=slot + 60))
        self.assertEqual(done, ["s-1: ok"])
        bodies = self.controls(channel)
        self.assertEqual(len(bodies), 1, bodies)
        self.assertIn("CONTROL bot.pause", bodies[0])
        self.assertIn("target=DeepSeek", bodies[0])
        self.assertIn(f"by={ADMIN_ID}", bodies[0])
        self.assertIn("via=schedule", bodies[0])
        self.assertIn("schedule=s-1", bodies[0])
        self.assertIn(f"run={iso(slot)}", bodies[0])
        claimed = S.get_schedule(store, "s-1")
        self.assertIsNotNone(claimed)
        self.assertEqual(claimed.last_run, iso(slot))
        self.assertEqual(claimed.last_status, "ok")
        self.assertEqual(claimed.runs, 1)
        self.assertEqual(self.notices(channel), [])
        # The next beat removes the finished one-off and never fires it again.
        clock.t = slot + 120
        self.assertEqual(run(channel._schedules_tick(now=slot + 120)), ["s-1: finished"])
        self.assertIsNone(S.get_schedule(store, "s-1"))
        self.assertEqual(len(self.controls(channel)), 1)

    def test_a_run_exactly_at_the_grace_edge_still_fires(self):
        clock, _shared, store, channel = self.setup_holder()
        slot = ts("2026-12-25T02:00:00Z")
        run(S.add_schedule(store, signed(ScheduleSpec(
            id="s-1", action="bot.pause", target="*", fire_at=iso(slot),
            created_by=f"admin:{ADMIN_ID}"))))
        clock.t = slot
        self.assertEqual(run(channel._schedules_tick(now=slot + 300)), ["s-1: ok"])
        self.assertEqual(len(self.controls(channel)), 1)

    def test_a_slot_missed_past_five_minutes_is_skipped_and_the_admin_told(self):
        clock, _shared, store, channel = self.setup_holder()
        slot = ts("2026-12-25T02:00:00Z")
        run(S.add_schedule(store, signed(ScheduleSpec(
            id="s-1", action="bot.pause", target="DeepSeek", fire_at=iso(slot),
            created_by=f"admin:{ADMIN_ID}"))))
        clock.t = slot
        done = run(channel._schedules_tick(now=slot + 301))
        self.assertEqual(done, ["s-1: missed"])
        self.assertEqual(self.controls(channel), [])
        notices = self.notices(channel)
        self.assertEqual(len(notices), 1, notices)
        text, _kwargs = notices[0]
        self.assertIn("s-1", text)
        self.assertIn("missed", text)
        self.assertIn("skipped", text)
        self.assertIsNone(S.get_schedule(store, "s-1"))
        self.assertEqual(run(channel._schedules_tick(now=slot + 400)), [])
        self.assertEqual(len(self.notices(channel)), 1)

    def test_a_daily_schedule_missed_moves_to_the_next_day(self):
        clock, _shared, store, channel = self.setup_holder()
        run(S.add_schedule(store, signed(ScheduleSpec(
            id="s-1", action="bot.pause", target="*", at="02:00", max_runs=5,
            created_by=f"admin:{ADMIN_ID}"))))
        missed_at = ts("2026-12-25T10:00:00Z")
        clock.t = missed_at
        self.assertEqual(run(channel._schedules_tick(now=missed_at)), ["s-1: missed"])
        self.assertEqual(self.controls(channel), [])
        self.assertEqual(len(self.notices(channel)), 1)
        got = S.get_schedule(store, "s-1")
        self.assertIsNotNone(got)
        self.assertEqual(got.last_run, "2026-12-25T02:00:00Z")
        self.assertEqual(got.last_status, "missed")
        self.assertEqual(got.runs, 0)
        # No repeat notice later that day.
        clock.t = missed_at + 600
        self.assertEqual(run(channel._schedules_tick(now=missed_at + 600)), [])
        self.assertEqual(len(self.notices(channel)), 1)
        # The next day's slot fires.
        next_day = ts("2026-12-26T02:01:00Z")
        clock.t = next_day
        self.assertEqual(run(channel._schedules_tick(now=next_day)), ["s-1: ok"])
        got = S.get_schedule(store, "s-1")
        self.assertEqual(got.last_run, "2026-12-26T02:00:00Z")
        self.assertEqual(got.last_status, "ok")
        self.assertEqual(got.runs, 1)
        self.assertEqual(len(self.controls(channel)), 1)

    def test_a_daily_schedule_stops_at_max_runs_and_is_removed(self):
        clock, _shared, store, channel = self.setup_holder()
        run(S.add_schedule(store, signed(ScheduleSpec(
            id="s-1", action="bot.pause", target="*", at="02:00", max_runs=2,
            created_by=f"admin:{ADMIN_ID}"))))
        for day in ("2026-12-25", "2026-12-26"):
            now = ts(f"{day}T02:01:00Z")
            clock.t = now
            self.assertEqual(run(channel._schedules_tick(now=now)), ["s-1: ok"])
        self.assertEqual(len(self.controls(channel)), 2)
        self.assertEqual(S.get_schedule(store, "s-1").runs, 2)
        later = ts("2026-12-27T02:01:00Z")
        clock.t = later
        self.assertEqual(run(channel._schedules_tick(now=later)), ["s-1: finished"])
        self.assertIsNone(S.get_schedule(store, "s-1"))
        self.assertEqual(len(self.controls(channel)), 2)

    def test_a_lease_holder_cannot_reset_runs_past_signed_max_runs(self):
        clock, _shared, store, channel = self.setup_holder()
        run(S.add_schedule(store, signed(ScheduleSpec(
            id="s-1", action="bot.pause", target="*", at="02:00", max_runs=1,
            created_by=f"admin:{ADMIN_ID}"))))
        first = ts("2026-12-25T02:01:00Z")
        clock.t = first
        self.assertEqual(run(channel._schedules_tick(now=first)), ["s-1: ok"])
        self.assertEqual(len(self.controls(channel)), 1)
        # A lease holder that rewrites the unsigned counter and markers to zero must not
        # buy another run beyond the signed max_runs.
        key = K.schedule("s-1")
        reset = replace(S.get_schedule(store, "s-1"), runs=0, last_run=None,
                        last_status=None)
        run(store.refresh())
        run(store.write(key, reset.to_dict(), base=store.version(key)))
        second = ts("2026-12-26T02:01:00Z")
        clock.t = second
        self.assertEqual(run(channel._schedules_tick(now=second)), ["s-1: finished"])
        self.assertEqual(len(self.controls(channel)), 1)
        self.assertIsNone(S.get_schedule(store, "s-1"))

    def test_save_schedule_refuses_a_lower_unsigned_run_counter(self):
        clock, _shared, store, _channel = self.setup_holder()
        spec = signed(ScheduleSpec(
            id="s-1", action="bot.pause", target="*", at="02:00", max_runs=3,
            created_by=f"admin:{ADMIN_ID}"))
        run(S.add_schedule(store, spec))
        self.assertTrue(run(S.save_schedule(store, replace(spec, runs=2))))
        self.assertFalse(run(S.save_schedule(store, replace(spec, runs=1))))
        self.assertEqual(S.get_schedule(store, "s-1").runs, 2)

    def test_a_daily_schedule_stops_after_until(self):
        clock, _shared, store, channel = self.setup_holder()
        run(S.add_schedule(store, signed(ScheduleSpec(
            id="s-1", action="bot.resume", target="*", at="02:00",
            until="2026-12-25", max_runs=10, created_by=f"admin:{ADMIN_ID}"))))
        day = "2026-12-25T02:01:00Z"
        clock.t = ts(day)
        self.assertEqual(run(channel._schedules_tick(now=ts(day))), ["s-1: ok"])
        later = ts("2026-12-26T02:01:00Z")
        clock.t = later
        self.assertEqual(run(channel._schedules_tick(now=later)), ["s-1: finished"])
        self.assertIsNone(S.get_schedule(store, "s-1"))
        self.assertEqual(len(self.controls(channel)), 1)

    def test_a_restart_never_fires_a_claimed_or_finished_slot_twice(self):
        # A holder crashed after claiming the slot: the next holder must not fire it.
        clock, _shared, store, channel = self.setup_holder()
        slot = ts("2026-12-25T02:00:00Z")
        spec = signed(ScheduleSpec(id="s-1", action="bot.pause", target="DeepSeek",
                            fire_at=iso(slot), created_by=f"admin:{ADMIN_ID}"))
        run(S.add_schedule(store, spec))
        run(S.save_schedule(store, replace(spec, last_run=iso(slot),
                                           last_status="claimed")))
        clock.t = slot
        self.assertEqual(run(channel._schedules_tick(now=slot + 30)), ["s-1: finished"])
        self.assertEqual(self.controls(channel), [])
        self.assertEqual(self.notices(channel), [])
        self.assertIsNone(S.get_schedule(store, "s-1"))

    def test_a_lease_handover_never_fires_twice(self):
        clock, shared, store, holder = self.setup_holder()
        slot = ts("2026-12-25T02:00:00Z")
        run(S.add_schedule(store, signed(ScheduleSpec(
            id="s-1", action="bot.pause", target="DeepSeek", fire_at=iso(slot),
            created_by=f"admin:{ADMIN_ID}"))))
        clock.t = slot
        self.assertEqual(run(holder._schedules_tick(now=slot + 30)), ["s-1: ok"])
        self.assertEqual(len(self.controls(holder)), 1)
        peer_store = MemoryStore("DeepSeek", shared, clock=clock)
        run(peer_store.start())
        peer = self.channel(alias="DeepSeek",
                            peers={"Claudebot": "Claude_obot"}, clock=clock, store=peer_store)
        run(store.release_lease())
        run(peer_store.refresh())
        run(peer_store.claim_lease(10 ** 9))
        clock.t = slot + 60
        self.assertEqual(run(peer._schedules_tick(now=slot + 60)), ["s-1: finished"])
        self.assertEqual(self.controls(peer), [])
        self.assertEqual(len(self.controls(holder)), 1)

    def test_an_unsigned_schedule_record_is_refused(self):
        clock, _shared, store, channel = self.setup_holder()
        slot = ts("2026-12-25T02:00:00Z")
        run(S.add_schedule(store, ScheduleSpec(
            id="s-1", action="bot.resume", target="DeepSeek", fire_at=iso(slot),
            created_by=f"admin:{ADMIN_ID}")))
        clock.t = slot
        self.assertEqual(run(channel._schedules_tick(now=slot + 30)), ["s-1: refused"])
        self.assertEqual(self.controls(channel), [])
        notices = self.notices(channel)
        self.assertEqual(len(notices), 1)
        self.assertIn("authorization", notices[0][0].lower())
        self.assertIsNone(S.get_schedule(store, "s-1"))

    def test_fire_time_rechecks_creator_is_still_admin(self):
        clock, _shared, store, channel = self.setup_holder()
        slot = ts("2026-12-25T02:00:00Z")
        run(S.add_schedule(store, signed(ScheduleSpec(
            id="s-1", action="bot.pause", target="DeepSeek", fire_at=iso(slot),
            created_by="admin:999"))))
        clock.t = slot
        self.assertEqual(run(channel._schedules_tick(now=slot + 30)), ["s-1: refused"])
        self.assertEqual(self.controls(channel), [])
        notices = self.notices(channel)
        self.assertEqual(len(notices), 1)
        self.assertIn("no longer the admin", notices[0][0])
        self.assertIsNone(S.get_schedule(store, "s-1"))

    def test_a_tampered_signed_schedule_is_refused(self):
        clock, _shared, store, channel = self.setup_holder()
        slot = ts("2026-12-25T02:00:00Z")
        original = signed(ScheduleSpec(
            id="s-1", action="bot.pause", target="DeepSeek", fire_at=iso(slot),
            created_by=f"admin:{ADMIN_ID}"))
        tampered = replace(original, action="bot.resume")
        run(S.add_schedule(store, tampered))
        clock.t = slot
        self.assertEqual(run(channel._schedules_tick(now=slot + 30)), ["s-1: refused"])
        self.assertEqual(self.controls(channel), [])
        notices = self.notices(channel)
        self.assertEqual(len(notices), 1)
        self.assertIn("authorization", notices[0][0].lower())
        self.assertIsNone(S.get_schedule(store, "s-1"))

    def test_a_schedule_without_a_configured_admin_public_key_is_refused(self):
        clock, _shared, store, channel = self.setup_holder(public_key=None)
        slot = ts("2026-12-25T02:00:00Z")
        run(S.add_schedule(store, signed(ScheduleSpec(
            id="s-1", action="bot.resume", target="DeepSeek", fire_at=iso(slot),
            created_by=f"admin:{ADMIN_ID}"))))
        clock.t = slot
        self.assertEqual(run(channel._schedules_tick(now=slot + 30)), ["s-1: refused"])
        self.assertEqual(self.controls(channel), [])
        self.assertEqual(len(self.notices(channel)), 1)
        self.assertIsNone(S.get_schedule(store, "s-1"))

    def test_fire_time_rechecks_target_alias_is_still_known(self):
        clock, _shared, store, channel = self.setup_holder()
        slot = ts("2026-12-25T02:00:00Z")
        run(S.add_schedule(store, signed(ScheduleSpec(
            id="s-1", action="bot.pause", target="Ghost", fire_at=iso(slot),
            created_by=f"admin:{ADMIN_ID}"))))
        clock.t = slot
        self.assertEqual(run(channel._schedules_tick(now=slot + 30)), ["s-1: refused"])
        self.assertEqual(self.controls(channel), [])
        self.assertEqual(len(self.notices(channel)), 1)
        self.assertIn("Ghost", self.notices(channel)[0][0])
        self.assertIsNone(S.get_schedule(store, "s-1"))

    def test_the_target_is_resolved_again_to_its_canonical_alias(self):
        clock, _shared, store, channel = self.setup_holder()
        slot = ts("2026-12-25T02:00:00Z")
        run(S.add_schedule(store, signed(ScheduleSpec(
            id="s-1", action="bot.pause", target="deepseek", fire_at=iso(slot),
            created_by=f"admin:{ADMIN_ID}"))))
        clock.t = slot
        self.assertEqual(run(channel._schedules_tick(now=slot + 30)), ["s-1: ok"])
        bodies = self.controls(channel)
        self.assertEqual(len(bodies), 1)
        self.assertIn("target=DeepSeek", bodies[0])

    def test_a_scheduled_resume_runs_while_the_holder_is_paused(self):
        clock, _shared, store, channel = self.setup_holder()
        channel._set_frozen(True, "pause")
        self.assertTrue(channel._frozen)
        slot = ts("2026-12-25T02:00:00Z")
        run(S.add_schedule(store, signed(ScheduleSpec(
            id="s-1", action="bot.resume", target="*", fire_at=iso(slot),
            created_by=f"admin:{ADMIN_ID}"))))
        clock.t = slot
        self.assertEqual(run(channel._schedules_tick(now=slot + 30)), ["s-1: ok"])
        self.assertFalse(channel._frozen)
        self.assertEqual(len(self.controls(channel)), 1)

    def test_a_star_target_applies_locally_and_to_peers(self):
        clock, _shared, store, channel = self.setup_holder()
        slot = ts("2026-12-25T02:00:00Z")
        run(S.add_schedule(store, signed(ScheduleSpec(
            id="s-1", action="bot.pause", target="*", fire_at=iso(slot),
            created_by=f"admin:{ADMIN_ID}"))))
        clock.t = slot
        self.assertEqual(run(channel._schedules_tick(now=slot + 30)), ["s-1: ok"])
        self.assertTrue(channel._frozen)
        self.assertEqual(channel._freeze_ref, "pause")
        bodies = self.controls(channel)
        self.assertEqual(len(bodies), 1)
        self.assertIn("target=*", bodies[0])

    def test_a_non_lease_holder_does_not_fire_or_claim(self):
        clock, shared, store, _holder = self.setup_holder()
        slot = ts("2026-12-25T02:00:00Z")
        run(S.add_schedule(store, signed(ScheduleSpec(
            id="s-1", action="bot.pause", target="DeepSeek", fire_at=iso(slot),
            created_by=f"admin:{ADMIN_ID}"))))
        other_store = MemoryStore("DeepSeek", shared, clock=clock)
        run(other_store.start())
        other = self.channel(alias="DeepSeek", peers={"Claudebot": "Claude_obot"},
                             clock=clock, store=other_store)
        clock.t = slot
        self.assertEqual(run(other._schedules_tick(now=slot + 30)), [])
        self.assertEqual(self.controls(other), [])
        got = S.get_schedule(store, "s-1")
        self.assertIsNone(got.last_run)
        self.assertIsNone(got.last_status)

    def test_save_schedule_is_cas_fenced_against_a_concurrent_update(self):
        class GateSaveStore(MemoryStore):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.entered = asyncio.Event()
                self.release = asyncio.Event()
                self._gated = False
                self.armed = False

            async def write(self, key, value, *, base=None, confirm=False):
                if self.armed and isinstance(value, dict) and not self._gated:
                    self._gated = True
                    self.entered.set()
                    await self.release.wait()
                return await super().write(key, value, base=base, confirm=confirm)

        clock = Clock(ts("2026-12-24T12:00:00Z"))
        shared = MemoryLog(clock=clock)
        store = GateSaveStore("Claudebot", shared, clock=clock)
        run(store.start())
        run(store.claim_lease(10 ** 9))
        slot = ts("2026-12-25T02:00:00Z")
        spec = signed(ScheduleSpec(
            id="s-1", action="bot.pause", target="DeepSeek", fire_at=iso(slot),
            created_by=f"admin:{ADMIN_ID}"))
        changed = signed(ScheduleSpec(
            id="s-1", action="bot.pause", target="Antigravity", fire_at=iso(slot),
            created_by=f"admin:{ADMIN_ID}"))
        other = signed(ScheduleSpec(
            id="s-1", action="bot.pause", target="*", fire_at=iso(slot),
            created_by=f"admin:{ADMIN_ID}"))
        run(S.add_schedule(store, spec))
        store.armed = True

        async def go():
            task = asyncio.create_task(S.save_schedule(store, changed))
            await asyncio.wait_for(store.entered.wait(), 5.0)
            await store.refresh()
            key = K.schedule("s-1")
            update = await store.write(key, other.to_dict(), base=store.version(key))
            store.release.set()
            saved = await asyncio.wait_for(task, 5.0)
            await store.refresh()
            return update.applied, saved, S.get_schedule(store, "s-1")

        applied, saved, got = run(go())
        self.assertTrue(applied)
        self.assertFalse(saved)
        self.assertEqual(got, other)

    def test_a_due_run_does_not_act_if_the_lease_is_lost_right_after_the_claim(self):
        class HandoverOnClaimStore(MemoryStore):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.hook = None

            async def write(self, key, value, **kwargs):
                result = await super().write(key, value, **kwargs)
                if isinstance(value, dict) and value.get("last_status") == "claimed" \
                        and self.hook is not None:
                    hook, self.hook = self.hook, None
                    await hook()
                return result

        clock = Clock(ts("2026-12-24T12:00:00Z"))
        shared = MemoryLog(clock=clock)
        store = HandoverOnClaimStore("Claudebot", shared, clock=clock)
        run(store.start())
        run(store.claim_lease(10 ** 9))
        channel = self.channel(alias="Claudebot", clock=clock, store=store)
        slot = ts("2026-12-25T02:00:00Z")
        run(S.add_schedule(store, signed(ScheduleSpec(
            id="s-1", action="bot.pause", target="DeepSeek", fire_at=iso(slot),
            created_by=f"admin:{ADMIN_ID}"))))

        async def lose_lease():
            await store.release_lease()

        store.hook = lose_lease
        clock.t = slot
        self.assertEqual(run(channel._schedules_tick(now=slot + 30)), [])
        self.assertEqual(self.controls(channel), [])
        got = S.get_schedule(store, "s-1")
        self.assertEqual(got.last_status, "claimed")
        self.assertEqual(self.notices(channel), [])


class PeerControlNoteTests(ScheduleFiringCase):
    def _setup_pair(self):
        clock, shared, store, holder = self.setup_holder()
        worker_store = MemoryStore("DeepSeek", shared, clock=clock)
        run(worker_store.start())
        worker = self.channel(alias="DeepSeek", peers={"Claudebot": "Claude_obot"},
                              clock=clock, store=worker_store)
        worker.current_coordinator = lambda **kwargs: "Claudebot"
        return clock, shared, store, holder, worker_store, worker

    def _fire_resume(self, clock, store, holder, worker_store):
        slot = ts("2026-12-25T02:00:00Z")
        run(S.add_schedule(store, signed(ScheduleSpec(
            id="s-1", action="bot.resume", target="DeepSeek", fire_at=iso(slot),
            created_by=f"admin:{ADMIN_ID}"))))
        clock.t = slot
        run(holder._schedules_tick(now=slot + 30))
        run(worker_store.refresh())
        bodies = self.controls(holder)
        self.assertEqual(len(bodies), 1)
        return bodies[0], slot

    def test_a_worker_applies_a_scheduled_control_note_with_matching_proof(self):
        clock, _shared, store, holder, worker_store, worker = self._setup_pair()
        body, _slot = self._fire_resume(clock, store, holder, worker_store)
        worker._set_frozen(True, "pause")
        replied = worker.apply_control_note(body, sender="Claudebot", author_id=999)
        self.assertEqual(replied, "applied: bot.resume")
        self.assertFalse(worker._frozen)

    def test_a_worker_refuses_a_scheduled_note_whose_creator_is_not_admin(self):
        clock, shared, store, holder, worker_store, worker = self._setup_pair()
        slot = ts("2026-12-25T02:00:00Z")
        bad = signed(ScheduleSpec(
            id="s-1", action="bot.resume", target="DeepSeek", fire_at=iso(slot),
            created_by="admin:999"))
        run(S.add_schedule(store, bad))
        run(S.save_schedule(store, replace(bad, last_run=iso(slot),
                                           last_status="claimed")))
        run(worker_store.refresh())
        body = press_mod.PressPolicy.log_line(
            "bot.resume", "DeepSeek", str(ADMIN_ID), ts("2026-12-25T02:00:30Z"), done=True)
        body += f" via=schedule schedule=s-1 run={iso(slot)}"
        worker._set_frozen(True, "pause")
        clock.t = slot
        refused = worker.apply_control_note(body, sender="Claudebot", author_id=999)
        self.assertIn("refused", refused)
        self.assertTrue(worker._frozen)

    def test_a_worker_refuses_a_scheduled_note_without_admin_authorization(self):
        clock, _shared, store, holder, worker_store, worker = self._setup_pair()
        slot = ts("2026-12-25T02:00:00Z")
        spec = ScheduleSpec(id="s-1", action="bot.resume", target="DeepSeek",
                            fire_at=iso(slot), created_by=f"admin:{ADMIN_ID}")
        run(S.add_schedule(store, spec))
        run(S.save_schedule(store, replace(spec, last_run=iso(slot),
                                           last_status="claimed")))
        run(worker_store.refresh())
        body = press_mod.PressPolicy.log_line(
            "bot.resume", "DeepSeek", str(ADMIN_ID), slot, done=True)
        body += f" via=schedule schedule=s-1 run={iso(slot)}"
        worker._set_frozen(True, "pause")
        clock.t = slot
        refused = worker.apply_control_note(body, sender="Claudebot", author_id=999)
        self.assertIn("refused", refused)
        self.assertTrue(worker._frozen)

    def test_a_stale_run_note_cannot_be_replayed(self):
        clock, _shared, store, holder, worker_store, worker = self._setup_pair()
        slot = ts("2026-12-25T02:00:00Z")
        spec = signed(ScheduleSpec(id="s-1", action="bot.resume", target="DeepSeek",
                            fire_at=iso(slot), created_by=f"admin:{ADMIN_ID}"))
        run(S.add_schedule(store, spec))
        run(S.save_schedule(store, replace(spec, last_run=iso(slot),
                                           last_status="ok")))
        run(worker_store.refresh())
        body = press_mod.PressPolicy.log_line(
            "bot.resume", "DeepSeek", str(ADMIN_ID), slot, done=True)
        body += f" via=schedule schedule=s-1 run={iso(slot)}"
        worker._set_frozen(True, "pause")
        clock.t = slot + runner.GRACE_SECONDS + runner.CLOCK_SKEW_SECONDS + 1
        refused = worker.apply_control_note(body, sender="Claudebot", author_id=999)
        self.assertIn("refused", refused)
        self.assertTrue(worker._frozen)

    def test_a_run_marker_off_the_signed_schedule_slot_is_refused(self):
        clock, _shared, store, holder, worker_store, worker = self._setup_pair()
        other = ts("2026-12-25T10:00:00Z")
        spec = signed(ScheduleSpec(
            id="s-1", action="bot.resume", target="DeepSeek", at="02:00", max_runs=5,
            created_by=f"admin:{ADMIN_ID}"))
        run(S.add_schedule(store, spec))
        run(S.save_schedule(store, replace(spec, last_run=iso(other),
                                           last_status="claimed")))
        run(worker_store.refresh())
        body = press_mod.PressPolicy.log_line(
            "bot.resume", "DeepSeek", str(ADMIN_ID), other, done=True)
        body += f" via=schedule schedule=s-1 run={iso(other)}"
        worker._set_frozen(True, "pause")
        clock.t = other
        refused = worker.apply_control_note(body, sender="Claudebot", author_id=999)
        self.assertIn("refused", refused)
        self.assertTrue(worker._frozen)

    def test_a_one_off_run_marker_off_fire_at_is_refused(self):
        clock, _shared, store, holder, worker_store, worker = self._setup_pair()
        slot = ts("2026-12-25T02:00:00Z")
        later = slot + 1000
        spec = signed(ScheduleSpec(
            id="s-1", action="bot.resume", target="DeepSeek", fire_at=iso(slot),
            created_by=f"admin:{ADMIN_ID}"))
        run(S.add_schedule(store, spec))
        run(S.save_schedule(store, replace(spec, last_run=iso(later),
                                           last_status="claimed")))
        run(worker_store.refresh())
        body = press_mod.PressPolicy.log_line(
            "bot.resume", "DeepSeek", str(ADMIN_ID), later, done=True)
        body += f" via=schedule schedule=s-1 run={iso(later)}"
        worker._set_frozen(True, "pause")
        clock.t = later
        refused = worker.apply_control_note(body, sender="Claudebot", author_id=999)
        self.assertIn("refused", refused)
        self.assertTrue(worker._frozen)

    def test_a_run_note_past_signed_max_runs_is_refused(self):
        clock, _shared, store, holder, worker_store, worker = self._setup_pair()
        spec = signed(ScheduleSpec(
            id="s-1", action="bot.resume", target="DeepSeek", at="02:00", max_runs=1,
            created_by=f"admin:{ADMIN_ID}"))
        run(S.add_schedule(store, spec))
        later = ts("2026-12-26T02:00:00Z")
        reset = replace(spec, runs=0, last_run=iso(later), last_status="claimed")
        run(S.save_schedule(store, reset))
        run(worker_store.refresh())
        body = press_mod.PressPolicy.log_line(
            "bot.resume", "DeepSeek", str(ADMIN_ID), later, done=True)
        body += f" via=schedule schedule=s-1 run={iso(later)}"
        worker._set_frozen(True, "pause")
        clock.t = later + 30
        refused = worker.apply_control_note(body, sender="Claudebot", author_id=999)
        self.assertIn("refused", refused)
        self.assertTrue(worker._frozen)

    def test_a_run_note_inside_the_clock_skew_slack_is_applied(self):
        clock, _shared, store, holder, worker_store, worker = self._setup_pair()
        body, slot = self._fire_resume(clock, store, holder, worker_store)
        worker._set_frozen(True, "pause")
        clock.t = slot + runner.GRACE_SECONDS + 30
        replied = worker.apply_control_note(body, sender="Claudebot", author_id=999)
        self.assertEqual(replied, "applied: bot.resume")
        self.assertFalse(worker._frozen)

    def test_a_plain_or_unproven_resume_note_is_still_refused(self):
        clock, _shared, store, holder, worker_store, worker = self._setup_pair()
        _body, slot = self._fire_resume(clock, store, holder, worker_store)
        plain = press_mod.PressPolicy.log_line(
            "bot.resume", "DeepSeek", str(ADMIN_ID), ts("2026-12-25T02:00:30Z"), done=True)
        worker._set_frozen(True, "pause")
        refused = worker.apply_control_note(plain, sender="Claudebot", author_id=999)
        self.assertIn("refused", refused)
        self.assertTrue(worker._frozen)
        # Wrong run marker is not proof either.
        wrong = plain + " via=schedule schedule=s-1 run=2026-12-25T03:00:00Z"
        refused = worker.apply_control_note(wrong, sender="Claudebot", author_id=999)
        self.assertIn("refused", refused)
        self.assertTrue(worker._frozen)
        # A previous/foreign sender is not the lease holder.
        good = plain + f" via=schedule schedule=s-1 run={iso(slot)}"
        refused = worker.apply_control_note(good, sender="Reasonix", author_id=999)
        self.assertIn("refused", refused)
        self.assertTrue(worker._frozen)
        # A bus note carries no Telegram author id, so a forged alias cannot prove a run.
        refused = worker.apply_control_note(good, sender="Claudebot", author_id=None)
        self.assertIn("refused", refused)
        self.assertTrue(worker._frozen)


class SchedulingVisibilityTests(ScheduleFiringCase):
    def test_status_and_dashboard_show_schedules_read_only(self):
        clock, _shared, store, channel = self.setup_holder()
        run(S.add_schedule(store, signed(ScheduleSpec(
            id="s-visible", action="bot.pause", target="*", at="02:00",
            max_runs=7, created_by=f"admin:{ADMIN_ID}"))))
        line = channel._status_line(None)
        self.assertIn("schedules=", line)
        self.assertIn("s-visible", line)
        self.assertIn("bot.pause", line)
        self.assertIn("at=02:00", line)
        self.assertIn("s-visible", channel.control_text(now=clock.t))
        page = channel.web_state(now=clock.t)
        self.assertEqual([row["id"] for row in page["schedules"]], ["s-visible"])
        row = page["schedules"][0]
        self.assertEqual((row["action"], row["target"], row["at"]), ("bot.pause", "*", "02:00"))
        self.assertEqual(row["max_runs"], 7)
        self.assertNotIn("created_by", row)

    def test_the_heartbeat_runs_due_schedules(self):
        clock, _shared, store, channel = self.setup_holder()
        slot = ts("2026-12-25T02:00:00Z")
        run(S.add_schedule(store, signed(ScheduleSpec(
            id="s-1", action="bot.pause", target="DeepSeek", fire_at=iso(slot),
            created_by=f"admin:{ADMIN_ID}"))))
        clock.t = slot
        run(channel._heartbeat_tick(now=slot + 30))
        self.assertEqual(len(self.controls(channel)), 1)
        self.assertEqual(S.get_schedule(store, "s-1").last_status, "ok")


if __name__ == "__main__":
    unittest.main()
