"""The desk process skeleton (dashboard v2 §3.3, slice 2.2, #577).

The desk is a Telegram bot with no agent and no model: it owns the Mini App token, connects
with it, and (from 2.3) reads the store. This slice is the process and its config: a
``desk.yaml`` schema, ``desk check``, and a start that reads updates without an agent.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import mock

from swarmly.telegram import cli

GOOD = """\
desk:
  name: SwarmDeskBot
  bot_token: "123:token"
  home_channel_id: -1001234567890
  admin_user_id: 42
"""

HOME = -1001234567890


def desk_yaml(tmp, text=GOOD):
    path = Path(tmp) / "desk.yaml"
    path.write_text(text, encoding="utf-8")
    return path


class FakeBot:
    def __init__(self, username="SwarmDeskBot", member=None):
        self.me = SimpleNamespace(id=9, username=username, can_read_all_group_messages=True)
        self.member = member or SimpleNamespace(status="administrator", can_manage_topics=True)
        self.deleted_webhooks = 0
        self.sent = []
        self.edits = []
        self.deleted = []
        self.editable = True
        self._next_id = 100
        self.session = SimpleNamespace(close=mock.AsyncMock())

    async def send_message(self, **kwargs):
        self.sent.append(kwargs)
        self._next_id += 1
        return SimpleNamespace(message_id=self._next_id)

    async def edit_message_text(self, **kwargs):
        if not self.editable:
            raise RuntimeError("Bad Request: message to edit not found")
        self.edits.append(kwargs)

    async def delete_message(self, **kwargs):
        self.deleted.append((kwargs.get("chat_id"), kwargs.get("message_id")))

    async def delete_webhook(self, **kwargs):
        self.deleted_webhooks += 1
        self.deleted_kwargs = kwargs

    async def get_me(self):
        return self.me

    async def get_chat_member(self, chat_id, user_id):
        return self.member


class FakeDispatcher:
    def __init__(self):
        self.polled = []

    async def start_polling(self, bot):
        self.polled.append(bot)


def cli_run(argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            code = cli.main(argv)
        except SystemExit as exc:      # an unknown command: what the parent commit does
            code = exc.code if isinstance(exc.code, int) else 2
    return code, out.getvalue(), err.getvalue()


class TestDeskYaml(unittest.TestCase):
    def test_a_desk_yaml_loads(self):
        from swarmly.telegram.desk.config import DeskConfig
        with TemporaryDirectory() as tmp:
            config = DeskConfig.load(desk_yaml(tmp))
        self.assertEqual(config.name, "SwarmDeskBot")
        self.assertEqual(config.username, "@SwarmDeskBot")
        self.assertEqual(config.bot_token, "123:token")
        self.assertEqual(config.home_channel_id, HOME)
        self.assertEqual(config.admin_user_id, 42)
        self.assertEqual(config.state_dir, Path.home() / ".swarmly")
        self.assertEqual(config.validate(), [])

    def test_the_environment_can_hold_the_token(self):
        from swarmly.telegram.desk.config import DeskConfig
        text = GOOD.replace('  bot_token: "123:token"\n', "  bot_token_env: DESK_TOKEN\n")
        with TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"DESK_TOKEN": "9:env"}):
            config = DeskConfig.load(desk_yaml(tmp, text))
        self.assertEqual(config.bot_token, "9:env")

    def test_missing_fields_are_all_reported(self):
        from swarmly.telegram.desk.config import DeskConfig
        config = DeskConfig.from_dict({"desk": {"name": "SwarmDeskBot"}})
        problems = "\n".join(config.validate())
        self.assertIn("desk.bot_token", problems)
        self.assertIn("desk.home_channel_id", problems)
        self.assertIn("desk.admin_user_id", problems)

    def test_the_page_port_and_public_host_are_optional(self):
        from swarmly.telegram.desk.config import DeskConfig
        with TemporaryDirectory() as tmp:
            config = DeskConfig.load(desk_yaml(tmp))
        self.assertEqual(config.web_port, 8787)
        self.assertEqual(config.public_host, "")
        with TemporaryDirectory() as tmp:
            extra = GOOD + "  web_port: 0\n  public_host: desk.example.ts.net\n"
            config = DeskConfig.load(desk_yaml(tmp, extra))
        self.assertEqual(config.web_port, 0)
        self.assertEqual(config.public_host, "desk.example.ts.net")
        self.assertEqual(config.validate(), [])

    def test_a_public_host_must_be_a_host_not_a_url(self):
        from swarmly.telegram.desk.config import DeskConfig
        with TemporaryDirectory() as tmp:
            config = DeskConfig.load(desk_yaml(tmp, GOOD + "  public_host: https://x/y\n"))
        self.assertTrue(any("public_host" in problem for problem in config.validate()))

    def test_a_state_topic_is_optional(self):
        from swarmly.telegram.desk.config import DeskConfig
        with TemporaryDirectory() as tmp:
            config = DeskConfig.load(desk_yaml(tmp, GOOD + "  state_topic_id: 1234\n"))
        self.assertEqual(config.state_topic_id, 1234)
        self.assertEqual(config.validate(), [])

    def test_the_github_identity_is_optional(self):
        from swarmly.telegram.desk.config import DeskConfig
        with TemporaryDirectory() as tmp:
            plain = DeskConfig.load(desk_yaml(tmp))
            config = DeskConfig.load(desk_yaml(tmp, GOOD + (
                "  github:\n    login: efty-swarm-bot\n    token_env: SWARM_GH\n")))
        self.assertIsNone(plain.github)
        self.assertEqual(config.github.login, "efty-swarm-bot")
        self.assertEqual(config.github.token_env, "SWARM_GH")
        self.assertEqual(config.validate(), [])

    def test_a_typo_in_the_github_block_is_named(self):
        from swarmly.telegram.desk.config import DeskConfig
        with TemporaryDirectory() as tmp:
            config = DeskConfig.load(desk_yaml(tmp, GOOD + "  github:\n    loging: x\n"))
        self.assertIn("desk.github.loging: unknown key", "\n".join(config.validate()))

    def test_a_typo_is_named_with_the_closest_key(self):
        from swarmly.telegram.desk.config import DeskConfig
        with TemporaryDirectory() as tmp:
            config = DeskConfig.load(desk_yaml(tmp, GOOD + "  bot_tokn: oops\n"))
        problems = "\n".join(config.validate())
        self.assertIn("desk.bot_tokn: unknown key", problems)
        self.assertIn("bot_token", problems)

    def test_a_missing_file_is_a_config_error(self):
        from swarmly.telegram.config import ConfigError
        from swarmly.telegram.desk.config import DeskConfig
        with self.assertRaises(ConfigError):
            DeskConfig.load(Path("/nonexistent/desk.yaml"))


class TestDeskCheck(unittest.TestCase):
    def test_check_validates_a_good_desk_yaml(self):
        with TemporaryDirectory() as tmp:
            code, out, err = cli_run(["--log-dir", "off", "desk", "check",
                                      "--config", str(desk_yaml(tmp)), "--offline"])
        self.assertEqual(code, 0, err)
        self.assertIn("SwarmDeskBot", out)
        self.assertIn("OK", out)

    def test_check_says_an_ephemeral_page_port_is_chosen_at_start(self):
        with TemporaryDirectory() as tmp:
            path = desk_yaml(tmp, GOOD + "  web_port: 0\n")
            code, out, err = cli_run(["--log-dir", "off", "desk", "check",
                                      "--config", str(path), "--offline"])
        self.assertEqual(code, 0, err)
        self.assertIn("127.0.0.1 (ephemeral)", out)
        self.assertNotIn("127.0.0.1:0", out)

    def test_check_reports_what_is_missing(self):
        with TemporaryDirectory() as tmp:
            path = desk_yaml(tmp, GOOD.replace('  bot_token: "123:token"\n', ""))
            code, out, err = cli_run(["--log-dir", "off", "desk", "check",
                                      "--config", str(path), "--offline"])
        self.assertEqual(code, 1, err)
        self.assertIn("desk.bot_token", out + err)

    def test_check_a_missing_file_says_so(self):
        code, out, err = cli_run(["--log-dir", "off", "desk", "check",
                                  "--config", "/nonexistent/desk.yaml", "--offline"])
        self.assertEqual(code, 2)
        self.assertIn("config not found", err)

    def test_check_asks_telegram_live(self):
        with TemporaryDirectory() as tmp, mock.patch("aiogram.Bot", return_value=FakeBot()):
            code, out, err = cli_run(["--log-dir", "off", "desk", "check",
                                      "--config", str(desk_yaml(tmp))])
        self.assertEqual(code, 0, err)
        self.assertIn("administrator", out)

    def test_check_refuses_a_token_for_another_bot(self):
        with TemporaryDirectory() as tmp, \
                mock.patch("aiogram.Bot", return_value=FakeBot(username="OtherBot")):
            code, out, err = cli_run(["--log-dir", "off", "desk", "check",
                                      "--config", str(desk_yaml(tmp))])
        self.assertEqual(code, 1, err)
        self.assertIn("OtherBot", out + err)

    def test_run_refuses_a_config_check_would_refuse(self):
        with TemporaryDirectory() as tmp:
            path = desk_yaml(tmp, GOOD.replace("  name: SwarmDeskBot\n", ""))
            code, out, err = cli_run(["--log-dir", "off", "desk", "run",
                                      "--config", str(path)])
        self.assertEqual(code, 2)
        self.assertIn("desk.name", err)

    def test_check_reports_a_malformed_token_without_a_traceback(self):
        text = GOOD.replace("123:token", "not-a-token")
        with TemporaryDirectory() as tmp:
            code, out, err = cli_run(["--log-dir", "off", "desk", "check",
                                      "--config", str(desk_yaml(tmp, text))])
        self.assertEqual(code, 1, err)
        self.assertIn("not a Telegram bot token", out + err)
        self.assertNotIn("Traceback", out + err)

    def test_run_reports_a_malformed_token_without_a_traceback(self):
        text = GOOD.replace("123:token", "not-a-token")
        with TemporaryDirectory() as tmp:
            code, out, err = cli_run(["--log-dir", "off", "desk", "run",
                                      "--config", str(desk_yaml(tmp, text))])
        self.assertEqual(code, 2, err)
        self.assertIn("not a Telegram bot token", out + err)
        self.assertNotIn("Traceback", out + err)

    def test_a_yaml_error_does_not_print_the_token(self):
        text = ('desk:\n  name: SwarmDeskBot\n'
                '  bot_token: "123:SUPERSECRET\n  home_channel_id: -1\n')
        with TemporaryDirectory() as tmp:
            code, out, err = cli_run(["--log-dir", "off", "desk", "check",
                                      "--config", str(desk_yaml(tmp, text)), "--offline"])
        self.assertEqual(code, 2)
        self.assertNotIn("SUPERSECRET", out + err)
        self.assertIn("could not read", err)

    def test_the_desk_commands_parse(self):
        parser = cli.build_parser()
        args = parser.parse_args(["desk", "check"])
        self.assertEqual((args.command, args.desk_command), ("desk", "check"))
        self.assertEqual(args.desk_config, "desk.yaml")
        args = parser.parse_args(["desk", "--config", "other.yaml", "run"])
        self.assertEqual(args.desk_config, "other.yaml")


class TestTheDeskPulse(unittest.TestCase):
    """§3.3: the desk says it is alive as itself, so workers can tell it went down."""

    def _app(self, **extra):
        from swarmly.telegram.desk.app import DeskApp
        from swarmly.telegram.desk.config import DeskConfig
        desk = {"name": "SwarmDeskBot", "bot_token": "1:x", "home_channel_id": HOME,
                "admin_user_id": 42}
        desk.update(extra)
        with TemporaryDirectory() as tmp:
            desk["state_dir"] = tmp
            return DeskApp(DeskConfig.from_dict({"desk": desk}), bot=FakeBot(),
                           dispatcher=FakeDispatcher(), serve_page=False)

    def test_the_pulse_is_a_status_pulse_a_worker_can_read(self):
        from swarmly.telegram.presence import Pulse
        from swarmly.telegram.wire import MessageType, parse_message
        app = self._app()
        envelope, body = parse_message(app.pulse_line(now=1000.0))
        self.assertEqual(envelope.type, MessageType.STATUS)
        self.assertEqual(envelope.intent, "PULSE")
        pulse = Pulse.from_dict(json.loads(body))
        self.assertEqual(pulse.alias, "SwarmDeskBot")
        self.assertEqual(pulse.role, "desk")
        self.assertTrue(pulse.status["desk"])

    def test_the_pulse_goes_to_the_state_topic_when_one_is_configured(self):
        app = self._app(state_topic_id=1234)
        asyncio.run(app.publish_pulse(now=1000.0))
        self.assertEqual(app.bot.sent[0]["message_thread_id"], 1234)

    def test_publishing_sends_one_silent_line_to_the_home_channel(self):
        app = self._app()
        asyncio.run(app.publish_pulse(now=1000.0))
        self.assertEqual(len(app.bot.sent), 1)
        sent = app.bot.sent[0]
        self.assertEqual(sent["chat_id"], HOME)
        self.assertTrue(sent["disable_notification"])
        self.assertIn("intent=PULSE", sent["text"])

    def test_second_beat_edits_in_place_and_does_not_send(self):
        from swarmly.telegram.desk.app import DeskApp
        from swarmly.telegram.desk.config import DeskConfig
        with TemporaryDirectory() as tmp:
            app = DeskApp(DeskConfig.from_dict({"desk": {
                "name": "SwarmDeskBot", "bot_token": "1:x", "home_channel_id": HOME,
                "admin_user_id": 42, "state_dir": tmp}}),
                bot=FakeBot(), dispatcher=FakeDispatcher(), serve_page=False)
            self.assertTrue(asyncio.run(app.publish_pulse(now=1000.0)))
            self.assertTrue(asyncio.run(app.publish_pulse(now=1060.0)))
            self.assertEqual(len(app.bot.sent), 1)
            self.assertEqual(len(app.bot.edits), 1)
            self.assertEqual(app.bot.edits[0]["chat_id"], HOME)
            self.assertEqual(app.bot.edits[0]["message_id"], 101)
            self.assertIn("intent=PULSE", app.bot.edits[0]["text"])

    def test_a_deleted_pulse_message_is_replaced(self):
        from swarmly.telegram.desk.app import DeskApp
        from swarmly.telegram.desk.config import DeskConfig
        with TemporaryDirectory() as tmp:
            app = DeskApp(DeskConfig.from_dict({"desk": {
                "name": "SwarmDeskBot", "bot_token": "1:x", "home_channel_id": HOME,
                "admin_user_id": 42, "state_dir": tmp}}),
                bot=FakeBot(), dispatcher=FakeDispatcher(), serve_page=False)
            self.assertTrue(asyncio.run(app.publish_pulse(now=1000.0)))
            app.bot.editable = False
            self.assertTrue(asyncio.run(app.publish_pulse(now=1060.0)))
            self.assertEqual(len(app.bot.sent), 2)
            app.bot.editable = True
            self.assertTrue(asyncio.run(app.publish_pulse(now=1120.0)))
            self.assertEqual(len(app.bot.sent), 2)
            self.assertEqual(app.bot.edits[-1]["message_id"], 102)

    def test_a_restart_edits_the_persisted_pulse_instead_of_sending_a_second_one(self):
        from swarmly.telegram.desk.app import DeskApp
        from swarmly.telegram.desk.config import DeskConfig
        with TemporaryDirectory() as tmp:
            cfg = {"desk": {"name": "SwarmDeskBot", "bot_token": "1:x",
                            "home_channel_id": HOME, "admin_user_id": 42,
                            "state_dir": tmp}}
            first = DeskApp(DeskConfig.from_dict(cfg), bot=FakeBot(),
                            dispatcher=FakeDispatcher(), serve_page=False)
            self.assertTrue(asyncio.run(first.publish_pulse(now=1000.0)))
            second = DeskApp(DeskConfig.from_dict(cfg), bot=FakeBot(),
                             dispatcher=FakeDispatcher(), serve_page=False)
            self.assertTrue(asyncio.run(second.publish_pulse(now=1060.0)))
            self.assertEqual(len(second.bot.sent), 0)
            self.assertEqual(len(second.bot.edits), 1)
            self.assertEqual(second.bot.edits[0]["message_id"], 101)

    def test_edited_message_handler_ignores_commands_and_accepts_pulses(self):
        app = self._app()
        dispatcher = app._build_dispatcher()
        self.assertTrue(dispatcher.edited_message.handlers,
                        "desk dispatcher must register edited_message")
        seen = []
        app.state = SimpleNamespace(on_edited_message=lambda ev: seen.append(ev) or True,
                                    on_message=lambda ev: False)
        asyncio.run(app.on_edited_message(SimpleNamespace(
            message_id=10, chat=SimpleNamespace(id=HOME),
            from_user=SimpleNamespace(id=5, username="CodexBot", is_bot=True),
            text="/status@SwarmDeskBot")))
        self.assertEqual(app.bot.sent, [], "an edited command must never reply")
        self.assertEqual(len(seen), 1)


class TestDeskStart(unittest.TestCase):
    def setUp(self):
        self._state = TemporaryDirectory()
        self.addCleanup(self._state.cleanup)

    def _app(self, **kwargs):
        from swarmly.telegram.desk.app import DeskApp
        from swarmly.telegram.desk.config import DeskConfig
        name = kwargs.pop("name", "SwarmDeskBot")
        kwargs.setdefault("serve_page", False)      # 2.4's page has its own tests
        return DeskApp(DeskConfig.from_dict({"desk": {
            "name": name, "bot_token": "1:x",
            "home_channel_id": HOME, "admin_user_id": 42,
            "state_dir": self._state.name}}), **kwargs)

    def test_it_starts_with_a_fake_bot_and_reads_updates(self):
        bot, dispatcher = FakeBot(), FakeDispatcher()
        app = self._app(bot=bot, dispatcher=dispatcher)
        asyncio.run(app.start())
        self.assertTrue((Path(self._state.name) / "dashboard.token").is_file())  # §9, 2.5
        self.assertEqual(bot.deleted_webhooks, 1)            # no webhook fights the poller
        self.assertEqual(dispatcher.polled, [bot])           # long polling is what reads
        asyncio.run(app.on_message(SimpleNamespace(
            message_id=7, chat=SimpleNamespace(id=HOME),
            from_user=SimpleNamespace(id=5), text="[Codex] STATUS PULSE")))
        self.assertEqual(app.messages_seen, 1)
        self.assertEqual(app.last_seen["chat_id"], HOME)
        self.assertEqual(app.last_seen["message_id"], 7)
        self.assertEqual(app.last_seen["text_length"], len("[Codex] STATUS PULSE"))
        self.assertNotIn("text", app.last_seen)              # metadata only: the desk sees DMs

    def test_the_update_log_carries_no_message_text(self):
        app = self._app(bot=FakeBot(), dispatcher=FakeDispatcher())
        with self.assertLogs("swarmly.telegram.desk.app", level="INFO") as captured:
            asyncio.run(app.on_message(SimpleNamespace(
                message_id=9, chat=SimpleNamespace(id=HOME),
                from_user=SimpleNamespace(id=5), text="SECRET admin words")))
        logged = "\n".join(captured.output)
        self.assertIn("chars=", logged)                     # the log did fire
        self.assertNotIn("SECRET", logged)

    def test_starting_the_desk_serves_the_page(self):
        from swarmly.telegram.desk.app import DeskApp
        from swarmly.telegram.desk.config import DeskConfig
        config = DeskConfig.from_dict({"desk": {
            "name": "SwarmDeskBot", "bot_token": "1:x",
            "home_channel_id": HOME, "admin_user_id": 42, "web_port": 0,
            "state_dir": self._state.name}})
        app = DeskApp(config, bot=FakeBot(), dispatcher=FakeDispatcher())
        asyncio.run(app.start())
        try:
            # 2.4: start() opens the read-only page too (port 0 here: ephemeral).
            self.assertIsNotNone(getattr(app, "server", None))
        finally:
            asyncio.run(app.stop())

    def test_starting_the_desk_attaches_the_store_reader(self):
        app = self._app(bot=FakeBot(), dispatcher=FakeDispatcher())
        asyncio.run(app.start())
        # 2.3: the desk reads the store and the pulses from the updates it already polls.
        self.assertIsNotNone(getattr(app, "state", None))

    def test_a_home_update_reaches_the_state_reader(self):
        class RecordingState:
            def __init__(self):
                self.events = []

            async def start(self):
                pass

            def on_message(self, event):
                self.events.append(event)

        state = RecordingState()
        app = self._app(bot=FakeBot(), dispatcher=FakeDispatcher(), state=state)
        asyncio.run(app.start())
        asyncio.run(app.on_message(SimpleNamespace(
            message_id=11, chat=SimpleNamespace(id=HOME),
            from_user=SimpleNamespace(id=5, username="Codex", is_bot=True),
            text="[Codex] STATUS PULSE")))
        self.assertEqual(len(state.events), 1)
        self.assertEqual(state.events[0].chat_id, HOME)
        self.assertTrue(state.events[0].author_is_bot)

    def test_an_update_from_another_chat_is_ignored(self):
        app = self._app(bot=FakeBot(), dispatcher=FakeDispatcher())
        asyncio.run(app.on_message(SimpleNamespace(
            message_id=8, chat=SimpleNamespace(id=-100999),
            from_user=SimpleNamespace(id=5), text="elsewhere")))
        self.assertEqual(app.messages_seen, 0)
        self.assertIsNone(app.last_seen)

    def test_an_empty_name_is_refused_before_the_webhook_is_touched(self):
        from swarmly.telegram.desk.app import DeskError
        app = self._app(bot=FakeBot("OtherBot"), dispatcher=FakeDispatcher(), name="")
        with self.assertRaises(DeskError):
            asyncio.run(app.start())
        self.assertEqual(app.bot.deleted_webhooks, 0)

    def test_a_token_for_another_bot_stops_the_start(self):
        from swarmly.telegram.desk.app import DeskError
        app = self._app(bot=FakeBot(username="OtherBot"), dispatcher=FakeDispatcher())
        with self.assertRaises(DeskError):
            asyncio.run(app.start())
        self.assertEqual(app.bot.deleted_webhooks, 0)        # identity first, then any change
        self.assertFalse((Path(self._state.name) / "dashboard.token").exists())

    def test_a_429_on_the_status_reply_is_logged_not_raised(self):
        from aiogram.exceptions import TelegramRetryAfter
        from aiogram.methods import SendMessage
        bot = FakeBot()
        app = self._app(bot=bot, dispatcher=FakeDispatcher())
        asyncio.run(app.start())

        async def flood(**kwargs):
            raise TelegramRetryAfter(method=SendMessage(chat_id=HOME, text="x"),
                                     message="Flood control exceeded", retry_after=5)

        bot.send_message = flood
        with self.assertLogs("swarmly.telegram.desk.app", level="WARNING") as captured:
            asyncio.run(app.on_message(SimpleNamespace(
                message_id=6, chat=SimpleNamespace(id=HOME),
                from_user=SimpleNamespace(id=42), text="/status@SwarmDeskBot")))
        self.assertTrue(any("could not answer" in r.getMessage()
                            for r in captured.records), captured.output)

    def test_the_message_handler_docstring_names_its_status_reply(self):
        from swarmly.telegram.desk.app import DeskApp
        doc = DeskApp.on_message.__doc__ or ""
        self.assertNotIn("answers nothing", doc)
        self.assertIn("/status", doc)

    def test_the_desk_module_docstring_names_its_status_reply(self):
        from swarmly.telegram.desk import app
        doc = app.__doc__ or ""
        self.assertNotIn("never answered", doc)
        self.assertIn("/status", doc)

    def test_stop_closes_the_bot_session(self):
        bot = FakeBot()
        app = self._app(bot=bot, dispatcher=FakeDispatcher())
        asyncio.run(app.start())
        asyncio.run(app.stop())
        bot.session.close.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
