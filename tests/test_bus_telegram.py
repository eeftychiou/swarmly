"""``bus.transport: telegram``: the Telegram store is the bus, said in one setting (25 Oct)."""

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from swarmly.telegram.config import AgentConfig, ConfigError
from swarmly.telegram import poll

BASE = {"agent": {"name": "b", "alias": "A", "bot_token": "1:x", "home_channel_id": -1,
                  "admin_user_id": 1},
        "adapter": {"type": "echo"}}


def config(bus, state):
    return AgentConfig.from_dict(dict(BASE, bus=bus, state=state))


class TelegramBusTests(unittest.TestCase):
    def test_no_checkout_no_polling_no_mirror_files(self):
        cfg = config({"transport": "telegram", "repo": "/old/bus", "poll_minutes": 5},
                     {"backend": "telegram"})
        self.assertEqual(cfg.bus.transport, "telegram")
        self.assertIsNone(cfg.bus.repo)
        self.assertIsNone(cfg.fallback.gitbus_root)
        self.assertFalse(cfg.bus.enabled)
        self.assertFalse(cfg.bus.mirror_handoffs)

    def test_it_needs_the_telegram_state_store(self):
        with self.assertRaises(ConfigError):
            config({"transport": "telegram"}, {"backend": "off"})
        with self.assertRaises(ConfigError):
            AgentConfig.from_dict(dict(BASE, bus={"transport": "telegram"}))

    def test_state_dir_beats_any_bus_checkout(self):
        cfg = SimpleNamespace(bus=SimpleNamespace(repo="/srv/bus"), fallback=None,
                              state=SimpleNamespace(dir="/srv/state"), source_path=None)
        self.assertEqual(poll.transport_state_root(cfg), Path("/srv/state"))

    def test_a_member_on_the_telegram_bus_has_joined_with_a_role(self):
        from swarmly.telegram.membership import Membership
        cfg = config({"transport": "telegram"}, {"backend": "telegram"})
        member = Membership.__new__(Membership)
        member.cfg = cfg
        member.state = SimpleNamespace(role="qa-tester", bus=None, bus_ready=False)
        member.dynamic = True
        self.assertTrue(member.bus_ready())
        self.assertTrue(member.joined())


if __name__ == "__main__":
    unittest.main()


class LocalHelpersTests(unittest.TestCase):
    def test_the_round_store_still_builds_on_the_telegram_bus(self):
        """Live, 25 Oct: the owed sweep raised 'unknown bus transport telegram'."""
        import tempfile
        from swarmly.telegram.channel import AgentChannel
        with tempfile.TemporaryDirectory() as tmp:
            cfg = AgentConfig.from_dict(dict(BASE, bus={"transport": "telegram"},
                                             state={"backend": "telegram", "dir": tmp}))
            channel = AgentChannel(cfg)
            self.assertIsNotNone(channel.round_store())


class TelegramBusDoesNotFetchGitTests(unittest.TestCase):
    """#715: with bus.transport: telegram nothing runs the legacy gitbus fetch.

    The local helpers (rounds, the heartbeat's owed sweep) still work from the state dir,
    but no GitTransport is built on it and no git fetch subprocess runs."""

    def channel(self, tmp):
        from swarmly.telegram.channel import AgentChannel
        cfg = AgentConfig.from_dict(dict(
            BASE,
            bus={"transport": "telegram", "repo": "/old/bus", "poll_minutes": 5},
            state={"backend": "telegram", "dir": tmp}))
        return AgentChannel(cfg)

    def test_the_config_clears_gitbus_polling(self):
        cfg = config({"transport": "telegram", "repo": "/old/bus", "poll_minutes": 5},
                     {"backend": "telegram"})
        self.assertEqual(cfg.fallback.gitbus_poll_minutes, 0)
        self.assertFalse(cfg.bus.enabled)

    def test_no_helper_runs_a_gitbus_fetch_or_read(self):
        import asyncio
        from unittest import mock
        with tempfile.TemporaryDirectory() as tmp:
            channel = self.channel(tmp)
            root = Path(tmp)

            async def go():
                with mock.patch("swarmly.transports.git.GitTransport.refresh") as refresh, \
                        mock.patch("swarmly.transports.git.subprocess.run") as run:
                    self.assertEqual(await channel.check_gitbus(), [])
                    channel._default_bus_pull(root)
                    self.assertEqual(channel._default_bus_read(root), [])
                    self.assertEqual(channel.round_store().rounds(), [])
                    self.assertIsNone(channel.control_round())
                    refresh.assert_not_called()
                    run.assert_not_called()

            asyncio.run(go())

    def test_check_gitbus_stays_inert_even_if_the_flags_are_forced_on(self):
        import asyncio
        from unittest import mock
        with tempfile.TemporaryDirectory() as tmp:
            channel = self.channel(tmp)
            channel.config.bus.enabled = True
            channel.config.bus.poll_minutes = 10
            channel.config.fallback.gitbus_poll_minutes = 10
            channel.config.bus.repo = tmp
            with mock.patch.object(channel, "_gitbus_pull") as pull, \
                    mock.patch.object(channel, "_gitbus_read") as reader:
                delivered = asyncio.run(channel.check_gitbus())
            self.assertEqual(delivered, [])
            pull.assert_not_called()
            reader.assert_not_called()

    def test_the_bus_tick_returns_without_sleeping_or_polling(self):
        import asyncio
        from unittest import mock
        with tempfile.TemporaryDirectory() as tmp:
            channel = self.channel(tmp)

            async def sleeper(_seconds):
                raise AssertionError("the telegram-bus tick must not loop")

            channel._sleep = sleeper
            with mock.patch.object(channel, "check_gitbus") as check, \
                    self.assertNoLogs("swarmly.telegram", level="DEBUG"):
                asyncio.run(channel._bus_tick())
            check.assert_not_called()

    def test_a_round_store_works_locally_with_no_git_transport(self):
        from unittest import mock
        with tempfile.TemporaryDirectory() as tmp:
            channel = self.channel(tmp)
            with mock.patch("swarmly.transports.git.GitTransport.refresh") as refresh, \
                    mock.patch("swarmly.transports.git.subprocess.run") as run:
                store = channel.round_store()
                self.assertIsNone(store.transport)
                self.assertEqual(store.rounds(), [])
                refresh.assert_not_called()
                run.assert_not_called()

    def test_relay_post_refuses_with_a_missing_bus_transport(self):
        import asyncio
        from unittest import mock
        from swarmly.telegram.relay import NoBusError, post_and_notify
        with tempfile.TemporaryDirectory() as tmp:
            channel = self.channel(tmp)
            # root= passes the earlier "no bus.repo" check, so the missing-transport guard
            # is the check that refuses (#787).
            with mock.patch("swarmly.bus.GitTransport",
                            side_effect=AssertionError("built a git transport")):
                with self.assertRaises(NoBusError) as caught:
                    asyncio.run(post_and_notify(channel, to="Codex", text="hi",
                                                root=Path(tmp)))
            self.assertIn("bus.transport: telegram", str(caught.exception))
            self.assertFalse((Path(tmp) / ".agents" / "inbox").exists())

    def test_the_round_store_guard_notes_the_missing_transport(self):
        from unittest import mock
        with tempfile.TemporaryDirectory() as tmp:
            channel = self.channel(tmp)
            with mock.patch("swarmly.transports.git.GitTransport",
                            side_effect=AssertionError("built a git transport")):
                with self.assertLogs("swarmly.telegram", level="DEBUG") as captured:
                    store = channel.round_store()
            self.assertIsNone(store.transport)
            self.assertTrue(any("no bus transport" in r.getMessage()
                                for r in captured.records), captured.output)

    def test_the_git_bus_still_refreshes(self):
        from unittest import mock
        with tempfile.TemporaryDirectory() as tmp:
            from swarmly.telegram.channel import AgentChannel
            cfg = AgentConfig.from_dict(dict(
                BASE, bus={"transport": "git", "repo": tmp, "poll_minutes": 10},
                fallback={"gitbus_ref": "main"}))
            channel = AgentChannel(cfg)
            self.assertIsNotNone(channel.bus_transport(Path(tmp)))
            with mock.patch("swarmly.transports.git.GitTransport.refresh") as refresh:
                channel._default_bus_pull(Path(tmp))
            refresh.assert_called_once()
