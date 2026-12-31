"""A frozen bot says so, a quota freeze ends by itself, and peers route work around it."""

import datetime as dt
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from swarmly.telegram.quota import describe_until, quota_resets_at, ttl_for
from tests.test_telegram_channel import ADMIN_ID, event, make_channel, make_config, run

QUOTA_ERROR = "Quota exceeded for this model. Please retry in 2h."
NOW = 1_800_000_000.0


def frozen_channel(adapter=None, detail=QUOTA_ERROR):
    channel = make_channel(make_config(adapter=adapter or {"type": "claude"}))
    wall = {"t": NOW}
    channel._wall = lambda: wall["t"]
    channel._test_wall = wall
    for _ in range(channel.config.limits.quota_freeze_threshold):
        run(channel._note_adapter_failure(detail))
    return channel


def admin_says(channel, text, message_id=10, thread_id=None):
    run(channel.handle_event(event(text, author_id=ADMIN_ID, username="alice", is_bot=False,
                                   message_id=message_id, thread_id=thread_id)))


class TestQuotaFreeze(unittest.TestCase):

    def test_the_freeze_ends_when_the_provider_says(self):
        channel = frozen_channel()
        self.assertTrue(channel._frozen)
        self.assertEqual(channel._freeze_until, NOW + 7200)
        notice = channel._test_sender.last
        self.assertIn("intent=FROZEN ref=quota", notice)
        self.assertIn("ttl=120m", notice)
        self.assertIn("its provider's quota ran out", notice)
        self.assertIn("/resume@HermesBot", notice)

    def test_a_stated_reset_time_freezes_on_the_first_failure(self):
        # Live run: Codex took a hand-off weeks before its quota reset and only posted ❌;
        # the peers learned nothing until two more turns had failed.
        channel = make_channel(make_config(adapter={"type": "codex"}))
        channel._wall = lambda: NOW
        run(channel._note_adapter_failure("You've hit your usage limit. Please retry in 2h."))
        self.assertTrue(channel._frozen)
        self.assertEqual(channel._freeze_until, NOW + 7200)
        self.assertIn("intent=FROZEN ref=quota", channel._test_sender.last)

    def test_without_a_reset_time_it_takes_the_threshold(self):
        channel = make_channel(make_config(adapter={"type": "codex"}))
        channel._wall = lambda: NOW
        run(channel._note_adapter_failure("429 Too Many Requests"))
        self.assertFalse(channel._frozen)

    def test_a_plain_429_with_a_retry_after_waits_for_the_threshold(self):
        """Review of #51: `Retry-After: 30` is a rate limit, not a quota that is gone. Freezing
        on it would announce FROZEN and hand the bot's work to its peers for half a minute."""
        channel = make_channel(make_config(adapter={"type": "codex"}))
        channel._wall = lambda: NOW
        run(channel._note_adapter_failure("429 Too Many Requests. Retry-After: 30"))
        self.assertFalse(channel._frozen)
        run(channel._note_adapter_failure("Rate limit reached. Please retry in 30s."))
        self.assertFalse(channel._frozen)                  # two of three: still not frozen
        run(channel._note_adapter_failure("429 Too Many Requests. Retry-After: 30"))
        self.assertTrue(channel._frozen)                   # the threshold still freezes it
        self.assertEqual(channel._freeze_until, NOW + 30)  # until the reset it named

    def test_a_quota_error_with_a_reset_time_still_freezes_at_once(self):
        channel = make_channel(make_config(adapter={"type": "codex"}))
        channel._wall = lambda: NOW
        run(channel._note_adapter_failure("Quota exceeded. Retry-After: 120"))
        self.assertTrue(channel._frozen)
        self.assertEqual(channel._freeze_until, NOW + 120)

    def test_without_a_reset_time_it_is_retried_after_the_interval(self):
        channel = frozen_channel(detail="429 Too Many Requests")
        self.assertEqual(channel._freeze_until, NOW + 60 * 60)

    def test_it_lifts_itself_at_that_time(self):
        channel = frozen_channel()
        channel._test_wall["t"] = NOW + 7201
        admin_says(channel, "@HermesBot are you there?")
        self.assertFalse(channel._frozen)
        self.assertTrue(any("intent=RESUMED" in s["text"] for s in channel._test_sender.sent))

    def test_a_person_who_addresses_it_is_told_once_per_topic(self):
        channel = frozen_channel()
        before = len(channel._test_sender.sent)
        admin_says(channel, "@HermesBot status check", message_id=11, thread_id=7)
        admin_says(channel, "@HermesBot hello?", message_id=12, thread_id=7)
        admin_says(channel, "no one named here", message_id=13, thread_id=8)
        told = channel._test_sender.sent[before:]
        self.assertEqual(len(told), 1)
        self.assertIn("Hermes is frozen", told[0]["text"])
        self.assertIn("/model@HermesBot", told[0]["text"])

    def test_switching_model_lifts_a_quota_freeze(self):
        channel = frozen_channel()
        admin_says(channel, "/model@HermesBot sonnet")
        replies = [s["text"] for s in channel._test_sender.sent]
        self.assertTrue(any("quota freeze is lifted to try sonnet" in r for r in replies))
        self.assertTrue(any("intent=RESUMED" in r for r in replies))
        self.assertFalse(channel._frozen)

    def test_switching_model_keeps_a_pause(self):
        channel = make_channel(make_config(adapter={"type": "claude"}))
        admin_says(channel, "/pause@HermesBot")
        admin_says(channel, "/model@HermesBot sonnet", message_id=11)
        self.assertIn("still frozen (the admin paused it)", channel._test_sender.last)
        self.assertTrue(channel._frozen)

    def test_bare_model_and_status_say_it_is_frozen(self):
        channel = frozen_channel()
        admin_says(channel, "/model@HermesBot")
        self.assertIn("Hermes is frozen", channel._test_sender.last)
        admin_says(channel, "/status@HermesBot", message_id=11)
        self.assertIn("blocker=frozen: its provider's quota ran out", channel._test_sender.last)

    def test_resume_tells_the_peers(self):
        channel = frozen_channel()
        admin_says(channel, "/resume@HermesBot")
        self.assertFalse(channel._frozen)
        self.assertTrue(any("intent=RESUMED" in s["text"] for s in channel._test_sender.sent))


class TestTheFiveHourLimit(unittest.TestCase):
    """#548: a provider limit with only an hour ("resets 7pm") froze Claude 7 turns late."""

    MESSAGE = "You've hit your 5-hour limit · resets 7pm (UTC)"

    def test_an_hour_only_reset_is_parsed(self):
        utc = dt.datetime.fromtimestamp(NOW, dt.timezone.utc).replace(
            hour=19, minute=0, second=0, microsecond=0).timestamp()
        local = dt.datetime.fromtimestamp(NOW).replace(
            hour=19, minute=0, second=0, microsecond=0)
        if local.timestamp() <= NOW:
            local += dt.timedelta(days=1)          # 19:00 here already passed: it is tomorrow
        self.assertEqual(quota_resets_at(self.MESSAGE, NOW), utc)
        self.assertEqual(quota_resets_at("resets 7pm", NOW), local.timestamp())

    @unittest.skipIf(sys.platform == "win32", "TZ is not a Windows knob")
    def test_the_utc_zone_is_not_the_hosts_local_one(self):
        """#549 review: a UTC CI makes local == UTC and hides this, so read it from New York."""
        expected = dt.datetime.fromtimestamp(NOW, dt.timezone.utc).replace(
            hour=19, minute=0, second=0, microsecond=0).timestamp()
        code = ("import time; time.tzset()\n"
                "from swarmly.telegram.quota import quota_resets_at\n"
                f"print(quota_resets_at('resets 7pm (UTC)', {NOW!r}))\n")
        out = subprocess.check_output(
            [sys.executable, "-c", code], env=dict(os.environ, TZ="America/New_York"),
            cwd=str(Path(__file__).resolve().parents[1]), text=True)
        self.assertEqual(float(out.strip()), expected)
        self.assertNotEqual(expected, NOW + 16 * 3600)   # 7pm in New York (EST) is +16h

    def test_a_bare_number_is_not_a_reset_time(self):
        # DeepSeek QA of #549: "resets 3h" (no "in") and "retry 3 times" are counts, not clocks.
        self.assertIsNone(quota_resets_at("quota resets 3h", NOW))
        self.assertIsNone(quota_resets_at("quota exceeded, retry 3 times", NOW))
        self.assertIsNone(quota_resets_at("quota exceeded, retry 3", NOW))

    def test_the_five_hour_limit_freezes_on_the_first_failure(self):
        channel = make_channel(make_config(adapter={"type": "claude"}))
        channel._wall = lambda: NOW
        run(channel._note_adapter_failure(self.MESSAGE))
        self.assertTrue(channel._frozen)
        self.assertEqual(channel._freeze_until,
                         dt.datetime.fromtimestamp(NOW, dt.timezone.utc).replace(
                             hour=19, minute=0, second=0, microsecond=0).timestamp())
        self.assertIn("intent=FROZEN ref=quota", channel._test_sender.last)


class TestPersistedFreeze(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name) / "agent.local.freeze.json"

    def _channel(self):
        config = make_config()
        config.source_path = Path(self.tmp.name) / "agent.local.yaml"
        channel = make_channel(config)
        channel._wall = lambda: NOW
        return channel

    def test_an_ended_quota_freeze_is_not_restored(self):
        self.state.write_text(json.dumps({"frozen": True, "ref": "quota", "until": NOW - 1}))
        channel = self._channel()
        run(channel._restore_freeze_state())
        self.assertFalse(channel._frozen)
        self.assertFalse(self.state.exists())

    def test_an_old_quota_freeze_gets_an_end(self):
        self.state.write_text(json.dumps({"frozen": True, "ref": "quota", "at": 5.0}))
        channel = self._channel()
        run(channel._restore_freeze_state())
        self.assertTrue(channel._frozen)
        self.assertEqual(channel._freeze_until, NOW + 3600)
        self.assertIn("Hermes is frozen", channel._test_sender.last)


class TestFrozenPeers(unittest.TestCase):

    def _peer(self, channel, text, message_id):
        run(channel.handle_event(event(text, username="CodexBot", is_bot=True,
                                       message_id=message_id)))

    def test_turns_and_status_name_a_frozen_peer_until_it_resumes(self):
        channel = make_channel()
        channel._wall = lambda: NOW
        self._peer(channel, "[A2A v1.1] STATUS to=* intent=FROZEN ref=quota ttl=120m", 1)
        self.assertEqual(channel.frozen_peers()["Codex"]["until"], NOW + 7200)
        note = channel._frozen_peers_note()
        self.assertIn("Frozen peers take no work", note)
        self.assertIn("Codex (quota ran out", note)
        admin_says(channel, "/status@HermesBot")
        self.assertIn("frozen_peers=Codex(quota)", channel._test_sender.last)
        self._peer(channel, "[A2A v1.1] STATUS to=* intent=RESUMED ref=quota", 2)
        self.assertEqual(channel.frozen_peers(), {})
        self.assertNotIn("Frozen peers", channel._frozen_peers_note())

    def test_a_peer_freeze_past_its_end_is_forgotten(self):
        channel = make_channel()
        wall = {"t": NOW}
        channel._wall = lambda: wall["t"]
        self._peer(channel, "[A2A v1.1] STATUS to=* intent=FROZEN ref=quota ttl=10m", 1)
        wall["t"] = NOW + 601
        self.assertEqual(channel.frozen_peers(), {})


class TestResetTimes(unittest.TestCase):

    def test_codex_clock_time(self):
        now = dt.datetime(2026, 10, 19, 9, 0).timestamp()
        text = "You've hit your usage limit. Upgrade or try again at Nov 16th, 2026 10:06 PM."
        self.assertEqual(quota_resets_at(text, now),
                         dt.datetime(2026, 11, 16, 22, 6).timestamp())

    def test_relative_and_header_forms(self):
        self.assertEqual(quota_resets_at("Please retry in 41.2s.", NOW), NOW + 41.2)
        self.assertEqual(quota_resets_at("Quota resets in 3 hours", NOW), NOW + 3 * 3600)
        self.assertEqual(quota_resets_at("HTTP 429, Retry-After: 120", NOW), NOW + 120)

    def test_no_time_or_an_implausible_one_is_none(self):
        self.assertIsNone(quota_resets_at("429 Too Many Requests", NOW))
        self.assertIsNone(quota_resets_at("retry in 400 days", NOW))

    def test_ttl_is_whole_minutes(self):
        self.assertEqual(ttl_for(NOW + 61, NOW), "2m")
        self.assertIsNone(ttl_for(None, NOW))


if __name__ == "__main__":
    unittest.main()


class TestPauseReachesThePeers(unittest.TestCase):
    """Live, 22 Oct: the admin paused Antigravity and Codex; Antigravity posted only "⏸
    paused", so the coordinator never recorded the freeze and kept asking it for QA."""

    def test_pause_and_resume_post_machine_lines(self):
        channel = make_channel()
        admin_says(channel, "/pause@HermesBot")
        self.assertIn("intent=FROZEN ref=pause", channel._test_sender.last)
        admin_says(channel, "/resume@HermesBot", message_id=11)
        self.assertIn("intent=RESUMED ref=pause", channel._test_sender.last)

    def test_a_peer_records_the_pause_and_its_end(self):
        channel = make_channel()
        run(channel.handle_event(event("[Codex] [A2A v1.1] STATUS to=* intent=FROZEN ref=pause"
                                       "\n\n⏸ Codex paused. /resume to continue.",
                                       username="CodexBot", is_bot=True, message_id=20)))
        self.assertIn("Codex", channel.frozen_peers())
        run(channel.handle_event(event("[Codex] [A2A v1.1] STATUS to=* intent=RESUMED ref=pause"
                                       "\n\n▶ Codex resumed.", username="CodexBot",
                                       is_bot=True, message_id=21)))
        self.assertNotIn("Codex", channel.frozen_peers())

    def test_a_frozen_pulse_freezes_the_peer_and_a_live_one_lifts_it(self):
        import json
        channel = make_channel()

        def pulse(frozen, message_id):
            body = json.dumps({"alias": "Codex", "at": NOW, "frozen": frozen,
                               "status": {"state": "paused" if frozen else "idle"}})
            run(channel.handle_event(event("[A2A v1.1] STATUS to=* intent=PULSE ref=Codex\n\n"
                                           + body, username="CodexBot", is_bot=True,
                                           message_id=message_id)))

        pulse(True, 30)
        self.assertEqual(channel.frozen_peers()["Codex"]["ref"], "pause")
        pulse(False, 31)
        self.assertNotIn("Codex", channel.frozen_peers())


class TestBareResumeKeepsQuotaFreeze(unittest.TestCase):
    """#900: a bare /resume lifts only ref=pause; quota freezes survive it."""

    def test_bare_resume_after_pause_keeps_quota_freeze_and_takes_no_turn(self):
        channel = frozen_channel()
        channel.is_coordinator = lambda **_: False
        until = channel._freeze_until
        admin_says(channel, "/pause", message_id=10)
        self.assertTrue(channel._frozen)
        self.assertEqual(channel._freeze_ref, "pause")
        self.assertIsNone(channel._freeze_until)

        admin_says(channel, "/resume", message_id=11)
        self.assertTrue(channel._frozen)
        self.assertEqual(channel._freeze_ref, "quota")
        self.assertEqual(channel._freeze_until, until)

        called = []
        orig_respond = channel.adapter.respond

        async def tracked_respond(msg):
            called.append(msg)
            return await orig_respond(msg)

        channel.adapter.respond = tracked_respond
        admin_says(channel, "@HermesBot take this", message_id=12)
        self.assertEqual(called, [])

    def test_bare_resume_keeps_quota_peers_and_reports_until_time(self):
        channel = make_channel()
        channel.is_coordinator = lambda **_: True
        channel._wall = lambda: NOW
        until = NOW + 7200
        channel._peers_frozen["Codex"] = {"ref": "quota", "until": until}
        channel._peers_frozen["Antigravity"] = {"ref": "pause", "until": None}
        channel._test_sender.sent.clear()

        admin_says(channel, "/resume", message_id=10)
        self.assertNotIn("Antigravity", channel.frozen_peers())
        self.assertIn("Codex", channel.frozen_peers())
        self.assertEqual(channel.frozen_peers()["Codex"]["ref"], "quota")
        self.assertIn("Codex", channel._frozen_peers_note())
        reply = channel._test_sender.last
        self.assertIn("Every bot resumed except Codex", reply)
        self.assertIn(f"Codex stays frozen: quota {describe_until(until)}", reply)

    def test_named_and_forced_resume_lift_quota_freeze(self):
        for cmd in ("/resume@HermesBot", "/resume Hermes force", "/resume @HermesBot force"):
            with self.subTest(cmd=cmd):
                channel = frozen_channel()
                channel._test_sender.sent.clear()
                admin_says(channel, cmd, message_id=10)
                self.assertFalse(channel._frozen)
                self.assertIsNone(channel._freeze_ref)
                self.assertIn("intent=RESUMED", channel._test_sender.last)

    def test_forced_resume_for_peer_does_not_trigger_bare_resume(self):
        channel = frozen_channel()
        channel.is_coordinator = lambda **_: True
        channel._peers_frozen["Antigravity"] = {"ref": "pause", "until": None}
        channel._test_sender.sent.clear()
        admin_says(channel, "/resume Codex force", message_id=10)
        self.assertTrue(channel._frozen)
        self.assertIn("Antigravity", channel.frozen_peers())
        self.assertEqual(channel._test_sender.sent, [])

    def test_bare_resume_without_pause_keeps_active_quota_and_lifts_expired_quota(self):
        channel = frozen_channel()
        channel.is_coordinator = lambda **_: True
        until = channel._freeze_until
        channel._test_sender.sent.clear()

        admin_says(channel, "/resume", message_id=10)
        self.assertTrue(channel._frozen)
        self.assertEqual(channel._freeze_ref, "quota")
        self.assertEqual(channel._freeze_until, until)
        self.assertIn(f"Hermes stays frozen: quota {describe_until(until)}",
                      channel._test_sender.last)

        channel._test_wall["t"] = until + 10
        channel._test_sender.sent.clear()
        admin_says(channel, "/resume", message_id=11)
        self.assertFalse(channel._frozen)
        self.assertIsNone(channel._freeze_ref)
        self.assertEqual(channel._test_sender.last.split("</b> ")[-1],
                         "⚙️ 📌 Every bot resumed.")

    def test_freeze_from_pulse_keeps_live_quota_but_updates_expired_or_inferred_quota(self):
        from types import SimpleNamespace as NS

        channel = make_channel()
        channel._wall = lambda: NOW
        pause_pulse = NS(frozen=True, status={"state": "paused", "freeze_ref": "pause"})

        channel._peers_frozen["Codex"] = {"ref": "quota", "until": NOW + 600}
        channel._freeze_from_pulse("Codex", pause_pulse)
        self.assertEqual(channel._peers_frozen["Codex"]["ref"], "quota")
        self.assertEqual(channel._peers_frozen["Codex"]["until"], NOW + 600)

        channel._peers_frozen["Codex"] = {"ref": "quota", "until": NOW - 1}
        channel._freeze_from_pulse("Codex", pause_pulse)
        self.assertEqual(channel._peers_frozen["Codex"]["ref"], "pause")
        self.assertIn("Codex", channel.frozen_peers())

        channel._peers_frozen["Codex"] = {"ref": "quota", "until": None, "ref_known": False}
        channel._freeze_from_pulse("Codex", pause_pulse)
        self.assertEqual(channel._peers_frozen["Codex"]["ref"], "pause")

    def test_paused_from_quota_survives_restart_before_bare_resume(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "agent.local.yaml"
            until = NOW + 7200

            cfg1 = make_config()
            cfg1.source_path = cfg_path
            ch1 = make_channel(cfg1)
            ch1._wall = lambda: NOW
            ch1.is_coordinator = lambda **_: False
            ch1._set_frozen(True, "quota", until=until)
            admin_says(ch1, "/pause", message_id=10)
            self.assertEqual(ch1._freeze_ref, "pause")

            cfg2 = make_config()
            cfg2.source_path = cfg_path
            ch2 = make_channel(cfg2)
            ch2._wall = lambda: NOW
            ch2.is_coordinator = lambda **_: False
            run(ch2._restore_freeze_state())
            self.assertTrue(ch2._frozen)
            self.assertEqual(ch2._freeze_ref, "pause")

            admin_says(ch2, "/resume", message_id=11)
            self.assertTrue(ch2._frozen)
            self.assertEqual(ch2._freeze_ref, "quota")
            self.assertEqual(ch2._freeze_until, until)
