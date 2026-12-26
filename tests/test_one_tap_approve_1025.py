"""#1025 acceptance: one tap on Approve, with a 15 second Undo instead of a second tap."""

from __future__ import annotations

import asyncio
import json
import os
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from swarmly.telegram import approval_card as ac
from swarmly.telegram import channel as channel_mod
from swarmly.telegram import control_press as cp

from tests.aio import run
from tests.test_approval_card_channel import (
    HEAD, NEW, PR, flat, request)
from tests.test_control_center import FakeBot
from tests.test_telegram_channel import (
    ADMIN_ID, GROUP, event, make_channel, make_config)

UNDO_PREFIX = "ctl:approval_undo:"
PENDING_TEXT = "Approved. Takes effect in 15 seconds"


class OneTapCase(unittest.TestCase):
    def channel(self, config=None):
        config = config or make_config(control={"chat_id": GROUP, "topic_id": 307})
        channel = make_channel(config)
        channel.bot = FakeBot(shared_pin=True)
        channel.control_round = lambda: None
        channel._wakes = []

        async def record_wake(card, req, head, recorded):
            channel._wakes.append((req.repo, req.number, head))
        channel._wake_for_card_approval = record_wake
        return channel

    def card(self, channel, req=None, *, now=1000.0):
        return run(channel._post_approval_card(req or request(), now=now))

    def tap(self, channel, data, *, user=ADMIN_ID, at=1000.0):
        observed = {}
        reply = run(channel.handle_control_press(
            cp.Press(user_id=user, data=data, at=at), observed=observed))
        return reply, observed

    def approve(self, channel, req=None, *, at=1000.0):
        req = req or request()
        return self.tap(channel, ac.callback_data(req), at=at)

    def undo(self, channel, req=None, *, user=ADMIN_ID, at=1000.0):
        req = req or request()
        return self.tap(channel, UNDO_PREFIX + req.key, user=user, at=at)


class ProtectedCardTests(OneTapCase):
    def test_one_tap_approves_after_the_undo_window_and_wakes_once(self):
        channel = self.channel()
        req = request()
        self.card(channel, req)
        reply, asked = self.approve(channel, req)
        self.assertNotEqual(asked.get("verdict"), cp.REFUSED, reply)
        self.assertIn(PENDING_TEXT, reply)
        self.assertEqual(channel._approvals, {})
        self.assertEqual(channel._wakes, [])
        self.assertEqual(len(channel.bot.sent), 1)        # no "Tap again" message
        self.assertIn(PENDING_TEXT, channel.bot.edits[-1]["text"])
        labels = [button[0] for button in flat(channel.bot.edits[-1]["reply_markup"])]
        self.assertIn("\u21a9\ufe0f Undo", labels)
        self.assertNotIn(ac.APPROVE_LABEL, labels)
        self.assertNotIn(ac.DISMISS_LABEL, labels)

        run(channel._approvals_tick(now=1014.0))
        self.assertEqual(channel._approvals, {})           # nothing inside the window
        self.assertEqual(channel._wakes, [])

        run(channel._approvals_tick(now=1015.0))
        self.assertIn("eeftychiou/swarmly#671", channel._approvals)
        entry = channel._approvals["eeftychiou/swarmly#671"]
        self.assertEqual(entry["head"], HEAD)
        self.assertEqual(entry["approved_by"], ADMIN_ID)
        self.assertEqual(channel._wakes, [("eeftychiou/swarmly", PR, HEAD)])
        self.assertIn("Approved by the admin", channel.bot.edits[-1]["text"])
        callbacks = [b[1] for b in flat(channel.bot.edits[-1]["reply_markup"])]
        self.assertNotIn(UNDO_PREFIX + req.key, callbacks)

        # A repeated tick applies nothing twice and wakes nobody again.
        run(channel._approvals_tick(now=1030.0))
        self.assertEqual(channel._wakes, [("eeftychiou/swarmly", PR, HEAD)])

    def test_undo_inside_the_window_leaves_nothing_and_approve_works_again(self):
        channel = self.channel()
        req = request()
        self.card(channel, req)
        self.approve(channel, req)
        reply, observed = self.undo(channel, req, at=1005.0)
        self.assertNotEqual(observed.get("verdict"), cp.REFUSED, reply)
        self.assertEqual(channel._approvals, {})
        self.assertEqual(channel._wakes, [])
        self.assertIn(ac.APPROVE_LABEL,
                      [b[0] for b in flat(channel.bot.edits[-1]["reply_markup"])])
        self.assertIn(ac.DISMISS_LABEL,
                      [b[0] for b in flat(channel.bot.edits[-1]["reply_markup"])])
        run(channel._approvals_tick(now=1030.0))
        self.assertEqual(channel._approvals, {})
        self.assertEqual(channel._wakes, [])
        # Approve then works again, on a fresh 15 second window.
        channel._test_clock["t"] = 1030.0
        self.approve(channel, req, at=1030.0)
        run(channel._approvals_tick(now=1044.0))
        self.assertEqual(channel._approvals, {})
        run(channel._approvals_tick(now=1045.0))
        self.assertIn("eeftychiou/swarmly#671", channel._approvals)
        self.assertEqual(len(channel._wakes), 1)

    def test_a_repeated_approve_tap_does_nothing_more_and_shows_no_error(self):
        channel = self.channel()
        req = request()
        self.card(channel, req)
        first, observed = self.approve(channel, req)
        self.assertNotEqual(observed.get("verdict"), cp.REFUSED, first)
        edits = len(channel.bot.edits)
        again, observed_again = self.approve(channel, req, at=1005.0)
        self.assertNotEqual(observed_again.get("verdict"), cp.REFUSED, again)
        self.assertIn(PENDING_TEXT, again)
        self.assertEqual(len(channel.bot.edits), edits)
        # It did not restart the window: still applies at the original deadline.
        run(channel._approvals_tick(now=1015.0))
        self.assertIn("eeftychiou/swarmly#671", channel._approvals)
        self.assertEqual(len(channel._wakes), 1)

    def test_a_moved_head_inside_the_window_records_nothing(self):
        channel = self.channel()
        req = request()
        old = self.card(channel, req)
        self.approve(channel, req)
        fresh = self.card(channel, request(head=NEW), now=1005.0)
        self.assertTrue(old.stale)
        self.assertFalse(fresh.stale)
        run(channel._approvals_tick(now=1030.0))
        self.assertEqual(channel._approvals, {})
        self.assertEqual(channel._wakes, [])
        superseded = [e["text"] for e in channel.bot.edits
                      if "Superseded" in e.get("text", "")]
        self.assertTrue(superseded, channel.bot.edits)
        self.assertIn("head moved", superseded[-1])

    def test_dismiss_inside_the_window_records_nothing(self):
        channel = self.channel()
        req = request()
        self.card(channel, req)
        self.approve(channel, req)
        reply = run(channel.handle_control_press(
            cp.Press(user_id=ADMIN_ID, data=ac.dismiss_callback_data(req), at=1005.0)))
        self.assertIn("Dismissed", reply)
        run(channel._approvals_tick(now=1030.0))
        self.assertEqual(channel._approvals, {})
        self.assertEqual(channel._wakes, [])
        self.assertIn("Dismissed", channel.bot.edits[-1]["text"])

    def test_a_non_admin_is_refused_for_both_approve_and_undo(self):
        channel = self.channel()
        req = request()
        self.card(channel, req)
        refused, observed = self.tap(channel, ac.callback_data(req), user=42)
        self.assertEqual(observed.get("reason"), cp.NOT_ADMIN, refused)
        self.assertEqual(channel._approvals, {})
        self.approve(channel, req)
        refused_undo, observed_undo = self.undo(channel, req, user=42, at=1005.0)
        self.assertEqual(observed_undo.get("reason"), cp.NOT_ADMIN, refused_undo)
        run(channel._approvals_tick(now=1015.0))
        self.assertIn("eeftychiou/swarmly#671", channel._approvals)
        self.assertIn(ADMIN_ID, [channel._approvals["eeftychiou/swarmly#671"][
            "approved_by"]])

    def test_a_restart_inside_the_window_neither_loses_nor_doubles_the_approval(self):
        with TemporaryDirectory() as tmp:
            config = make_config(control={"chat_id": GROUP, "topic_id": 307})
            config.source_path = Path(tmp) / "config.yaml"
            config.state.dir = tmp
            channel = self.channel(config)
            req = request()
            self.card(channel, req, now=1000.0)
            self.approve(channel, req, at=1000.0)

            restarted = make_config(control={"chat_id": GROUP, "topic_id": 307})
            restarted.source_path = config.source_path
            restarted.state.dir = tmp
            again = self.channel(restarted)
            again.bot = FakeBot(shared_pin=True)
            self.assertIn(req.key, again._approval_cards)
            self.assertEqual(again._approval_cards[req.key].extra.get(
                "approve_pending", {}).get("head"), HEAD)
            run(again._approvals_tick(now=1015.0))
            self.assertIn("eeftychiou/swarmly#671", again._approvals)
            self.assertEqual(len(again._wakes), 1)
            run(again._approvals_tick(now=1030.0))
            self.assertEqual(len(again._wakes), 1)

    def test_a_bot_frozen_inside_the_window_records_nothing(self):
        channel = self.channel()
        req = request()
        self.card(channel, req)
        self.approve(channel, req)
        channel._frozen = True
        channel._freeze_ref = "quarantine"
        run(channel._approvals_tick(now=1015.0))
        self.assertEqual(channel._approvals, {})
        self.assertEqual(channel._wakes, [])
        self.assertIn("quarantined", channel.bot.edits[-1]["text"])
        self.assertIn(ac.APPROVE_LABEL,
                      [b[0] for b in flat(channel.bot.edits[-1]["reply_markup"])])

    def test_dashboard_approve_and_undo_take_one_press_with_the_same_window(self):
        channel = self.channel()
        req = request()
        self.card(channel, req)
        asked = run(channel.dashboard_action({"action": "approval", "target": req.key}))
        self.assertTrue(asked["ok"], asked)
        self.assertNotIn("confirm", asked)
        self.assertIn(PENDING_TEXT, asked["text"])
        self.assertEqual(channel._approvals, {})
        undone = run(channel.dashboard_action(
            {"action": "approval_undo", "target": req.key}))
        self.assertTrue(undone["ok"], undone)
        self.assertEqual(channel._approvals, {})
        run(channel._approvals_tick(now=1030.0))
        self.assertEqual(channel._approvals, {})

    def test_typed_approve_is_unchanged_and_cancels_the_pending_window(self):
        channel = self.channel()
        req = request()
        self.card(channel, req)
        self.approve(channel, req)
        run(channel.handle_event(event(
            f"/approve eeftychiou/swarmly#{PR} {HEAD}", author_id=ADMIN_ID,
            username="admin", is_bot=False, thread_id=307, message_id=11)))
        self.assertIn("eeftychiou/swarmly#671", channel._approvals)
        self.assertEqual(channel._approvals["eeftychiou/swarmly#671"]["head"], HEAD)
        run(channel._approvals_tick(now=1030.0))
        self.assertEqual(channel._wakes, [])

    def test_inbox_link_clears_once_the_approval_takes_effect(self):
        from tests.test_admin_inbox_links_1006 import RecordingBot
        with TemporaryDirectory() as tmp:
            config = make_config(
                control={"chat_id": GROUP, "topic_id": 307},
                limits={"admin_inbox_topic_id": 50})
            config.source_path = Path(tmp) / "config.yaml"
            config.state.dir = tmp
            channel = self.channel(config)
            channel.bot = RecordingBot()
            channel._inbox_links_upgraded = True
            req = request()
            self.card(channel, req)
            run(channel._sync_admin_inbox(now=1000.0))
            self.assertTrue(any(f"approval:{req.key}" in k
                                for k in channel._inbox_links))
            self.approve(channel, req)
            # Still linked while the Undo window is open.
            self.assertTrue(any(f"approval:{req.key}" in k
                                for k in channel._inbox_links))
            run(channel._approvals_tick(now=1015.0))
            self.assertIn("eeftychiou/swarmly#671", channel._approvals)
            self.assertFalse(any(f"approval:{req.key}" in k
                                 for k in channel._inbox_links))


class LegacyUpgradeTests(OneTapCase):
    def test_armed_cards_go_back_to_open_and_their_tap_again_messages_are_removed(self):
        with TemporaryDirectory() as tmp:
            config = make_config(control={"chat_id": GROUP, "topic_id": 307})
            config.source_path = Path(tmp) / "config.yaml"
            config.state.dir = tmp
            card = ac.Card(
                request=request(), chat_id=GROUP, thread_id=307, message_id=501,
                posted_at=1000.0,
                extra={"confirm_armed": True, "confirm_message_id": 777})
            probe = self.channel(config)
            path = probe._approval_cards_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({"cards": [ac.card_to_dict(card)]}),
                            encoding="utf-8")

            class Bot(FakeBot):
                def __init__(self):
                    super().__init__(shared_pin=True)
                    self.deleted = []

                async def delete_message(self, **kwargs):
                    self.deleted.append((int(kwargs["chat_id"]),
                                         int(kwargs["message_id"])))
                    return True

            channel = self.channel(config)
            channel.bot = Bot()
            self.assertNotIn("confirm_armed",
                             channel._approval_cards[request().key].extra)
            run(channel._approvals_tick(now=1010.0))
            self.assertEqual(channel._approvals, {})
            self.assertEqual(channel._wakes, [])
            self.assertIn((GROUP, 777), channel.bot.deleted)
            labels = [b[0] for b in flat(channel.bot.edits[-1]["reply_markup"])]
            self.assertIn(ac.APPROVE_LABEL, labels)
            self.assertIn(ac.DISMISS_LABEL, labels)
            self.assertNotIn(PENDING_TEXT, channel.bot.edits[-1]["text"])


class ReleaseCardTests(unittest.TestCase):
    def test_one_tap_release_signs_only_after_the_window_and_undo_signs_nothing(self):
        from swarmly.telegram import admin_release
        from tests.test_quarantine import channel as qchannel
        from tests.test_unquarantine import EVENT, card, quarantined
        from tests.test_approval_card_channel import press as make_press

        private, public = admin_release.generate_keypair()
        cfg = make_config(security={"admin_public_key": public,
                                    "admin_signing_key_env": "TEST_ADMIN_RELEASE_KEY"})
        ch = qchannel(config=cfg)
        ch.bot = FakeBot(shared_pin=True)
        with mock.patch.dict(os.environ, {"TEST_ADMIN_RELEASE_KEY": private}):
            quarantined(ch, "codex")
            card(ch)
            req = ac.release_request(EVENT, ["codex"], asked_by="hermes", at=1.0)
            ch._approval_cards[req.key] = ac.Card(
                request=req, chat_id=GROUP, message_id=1)
            asked = {}
            reply = run(ch.handle_control_press(
                make_press(ac.callback_data(req), at=1000.0), observed=asked))
            self.assertNotEqual(asked.get("verdict"), cp.REFUSED, reply)
            self.assertIn(PENDING_TEXT, reply)
            self.assertNotIn(EVENT, getattr(ch.state_link, "quarantine_releases", {}))
            self.assertIn("codex", ch._quarantine_view())
            # Undo inside the window signs nothing and leaves the card open.
            undone = {}
            undo_reply = run(ch.handle_control_press(
                make_press(UNDO_PREFIX + req.key, at=1005.0), observed=undone))
            self.assertNotEqual(undone.get("verdict"), cp.REFUSED, undo_reply)
            self.assertNotIn(EVENT, getattr(ch.state_link, "quarantine_releases", {}))
            self.assertIn("codex", ch._quarantine_view())
            self.assertIn(ac.APPROVE_LABEL,
                          [b[0] for b in flat(ch.bot.edits[-1]["reply_markup"])])
            # Approve again and let the window pass: now the release is signed.
            run(ch.handle_control_press(
                make_press(ac.callback_data(req), at=1010.0)))
            run(ch._approvals_tick(now=1025.0))
            record = ch.state_link.quarantine_releases[EVENT]
            self.assertTrue(admin_release.verify_release(record, EVENT, public,
                                                         alias="codex"))
            self.assertNotIn("codex", ch._quarantine_view())




class LegacyRestartMigrationTests(OneTapCase):
    def test_tap_again_message_survives_a_restart_before_migration(self):
        with TemporaryDirectory() as tmp:
            config = make_config(control={"chat_id": GROUP, "topic_id": 307})
            config.source_path = Path(tmp) / "config.yaml"
            config.state.dir = tmp
            probe = self.channel(config)
            path = probe._approval_cards_path()
            card = ac.Card(
                request=request(), chat_id=GROUP, thread_id=307, message_id=501,
                posted_at=1000.0,
                extra={"confirm_armed": True, "confirm_message_id": 777})
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({"cards": [ac.card_to_dict(card)]}),
                            encoding="utf-8")

            first = self.channel(config)
            first.bot = None
            run(first._approvals_tick(now=1010.0))

            class Bot(FakeBot):
                def __init__(self):
                    super().__init__(shared_pin=True)
                    self.deleted = []

                async def delete_message(self, **kw):
                    self.deleted.append((int(kw["chat_id"]),
                                         int(kw["message_id"])))
                    return True

            second = self.channel(config)
            second.bot = Bot()
            run(second._approvals_tick(now=1020.0))
            self.assertIn((GROUP, 777), second.bot.deleted)

    def test_crash_after_deleting_a_tap_again_message_clears_the_marker(self):
        with TemporaryDirectory() as tmp:
            config = make_config(control={"chat_id": GROUP, "topic_id": 307})
            config.source_path = Path(tmp) / "config.yaml"
            config.state.dir = tmp
            probe = self.channel(config)
            path = probe._approval_cards_path()
            card = ac.Card(
                request=request(), chat_id=GROUP, thread_id=307, message_id=501,
                posted_at=1000.0,
                extra={"legacy_tap_again": True, "legacy_tap_again_ids": [777]})
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({"cards": [ac.card_to_dict(card)]}),
                            encoding="utf-8")

            class Bot(FakeBot):
                def __init__(self):
                    super().__init__(shared_pin=True)
                    self.deleted = []

                async def delete_message(self, **kw):
                    # The message was already deleted before the crash that lost our progress.
                    raise RuntimeError("Bad Request: message to delete not found")

            channel = self.channel(config)
            channel.bot = Bot()
            run(channel._approvals_tick(now=1020.0))
            saved = json.loads(path.read_text(encoding="utf-8"))["cards"][0]
            self.assertNotIn("legacy_tap_again", saved["extra"])
            self.assertNotIn("legacy_tap_again_ids", saved["extra"])
            self.assertIn(ac.APPROVE_LABEL,
                          [b[0] for b in flat(channel.bot.edits[-1]["reply_markup"])])


class RebootClockTests(OneTapCase):
    def test_host_reboot_does_not_delay_a_pending_approval(self):
        with TemporaryDirectory() as tmp:
            config = make_config(control={"chat_id": GROUP, "topic_id": 307})
            config.source_path = Path(tmp) / "config.yaml"
            config.state.dir = tmp
            channel = self.channel(config)
            channel._clock = lambda: 5000.0
            channel._wall = lambda: 1_800_000_000.0
            req = request()
            run(channel._post_approval_card(req, now=5000.0))
            self.approve(channel, req, at=5000.0)

            restarted = self.channel(config)
            restarted._clock = lambda: 100.0
            restarted._wall = lambda: 1_800_000_010.0
            restarted.bot = FakeBot(shared_pin=True)
            run(restarted._approvals_tick(now=105.0))
            self.assertIn("eeftychiou/swarmly#671", restarted._approvals)
            self.assertEqual(len(restarted._wakes), 1)


class TimerAndRaceTests(unittest.IsolatedAsyncioTestCase):
    def channel(self, *, clock=None):
        config = make_config(control={"chat_id": GROUP, "topic_id": 307})
        kwargs = {"clock": clock} if clock is not None else {}
        channel = make_channel(config, **kwargs)
        channel.bot = FakeBot(shared_pin=True)
        channel.control_round = lambda: None
        channel._wakes = []

        async def record_wake(card, req, head, recorded):
            channel._wakes.append((req.repo, req.number, head))
        channel._wake_for_card_approval = record_wake
        return channel

    async def test_undo_pressed_while_the_approval_is_being_applied_is_refused(self):
        channel = self.channel()
        req = request()
        await channel._post_approval_card(req, now=1000.0)
        asked = {}
        reply = await channel.handle_control_press(
            cp.Press(user_id=ADMIN_ID, data=ac.callback_data(req), at=1000.0),
            observed=asked)
        self.assertNotEqual(asked.get("verdict"), cp.REFUSED, reply)
        entered, release = asyncio.Event(), asyncio.Event()
        original = channel._write_approval_change

        async def gated(mutator):
            entered.set()
            await release.wait()
            return await original(mutator)

        channel._write_approval_change = gated
        apply_task = asyncio.create_task(
            channel._apply_pending_approval(req.key, now=1015.0))
        await entered.wait()
        undone = {}
        undo_reply = await channel.handle_control_press(
            cp.Press(user_id=ADMIN_ID, data=UNDO_PREFIX + req.key, at=1016.0),
            observed=undone)
        self.assertEqual(undone.get("verdict"), cp.REFUSED, undo_reply)
        self.assertIn("approve_pending", channel._approval_cards[req.key].extra)
        dismissed = {}
        dismiss_reply = await channel.handle_control_press(
            cp.Press(user_id=ADMIN_ID, data=ac.dismiss_callback_data(req), at=1016.0),
            observed=dismissed)
        self.assertEqual(dismissed.get("verdict"), cp.REFUSED, dismiss_reply)
        release.set()
        await apply_task
        self.assertIn("eeftychiou/swarmly#671", channel._approvals)
        self.assertEqual(len(channel._wakes), 1)
        self.assertNotIn("approve_pending", channel._approval_cards[req.key].extra)

    async def test_the_real_timer_task_applies_after_the_window(self):
        channel = self.channel(clock=time.monotonic)
        req = request()
        await channel._post_approval_card(req)
        with mock.patch.object(ac, "UNDO_SECONDS", 0.02):
            asked = {}
            reply = await channel.handle_control_press(
                cp.Press(user_id=ADMIN_ID, data=ac.callback_data(req), at=0.0),
                observed=asked)
            self.assertNotEqual(asked.get("verdict"), cp.REFUSED, reply)
            self.assertIn(PENDING_TEXT, reply)
            self.assertEqual(channel._approvals, {})
            for _ in range(300):
                if "eeftychiou/swarmly#671" in channel._approvals:
                    break
                await asyncio.sleep(0.01)
        self.assertIn("eeftychiou/swarmly#671", channel._approvals)
        self.assertEqual(len(channel._wakes), 1)

    async def test_an_early_timer_wake_does_not_drop_the_timer(self):
        clock = {"t": 1000.0}
        channel = self.channel(clock=lambda: clock["t"])
        req = request()
        await channel._post_approval_card(req, now=1000.0)
        real_sleep = asyncio.sleep
        calls = {"n": 0}

        async def early_sleep(delay):
            calls["n"] += 1
            if calls["n"] == 1:
                await real_sleep(0)                  # woke before the deadline
            else:
                clock["t"] = 1000.02
                await real_sleep(0)

        with mock.patch.object(ac, "UNDO_SECONDS", 0.02), \
                mock.patch.object(channel_mod.asyncio, "sleep",
                                  side_effect=early_sleep):
            asked = {}
            reply = await channel.handle_control_press(
                cp.Press(user_id=ADMIN_ID, data=ac.callback_data(req), at=1000.0),
                observed=asked)
            self.assertNotEqual(asked.get("verdict"), cp.REFUSED, reply)
            self.assertIn(PENDING_TEXT, reply)
            for _ in range(20):
                if "eeftychiou/swarmly#671" in channel._approvals:
                    break
                await real_sleep(0)
        self.assertIn("eeftychiou/swarmly#671", channel._approvals)
        self.assertGreaterEqual(calls["n"], 2)


if __name__ == "__main__":      # pragma: no cover
    unittest.main()
