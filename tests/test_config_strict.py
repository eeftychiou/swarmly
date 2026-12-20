"""Review P1-7: the transport config loader parses booleans and numbers strictly and names
keys it does not read, instead of guessing or ignoring them without a word."""

import asyncio
import io
import os
import unittest
from contextlib import redirect_stdout
from unittest import mock

from swarmly.telegram import cli
from swarmly.telegram.config import ConfigError, unknown_keys
from tests.test_telegram_channel import make_config


class TestBooleans(unittest.TestCase):

    def test_a_quoted_false_turns_the_adapter_off(self):
        self.assertFalse(make_config(adapter={"type": "echo", "enabled": "false"}).adapter.enabled)
        self.assertFalse(make_config(adapter={"type": "echo", "enabled": "off"}).adapter.enabled)
        self.assertTrue(make_config(adapter={"type": "echo", "enabled": "yes"}).adapter.enabled)

    def test_a_quoted_false_turns_the_bus_off(self):
        self.assertFalse(make_config(bus={"enabled": "false"}).bus.enabled)

    def test_anything_else_is_an_error_naming_the_key(self):
        for section, values in (("adapter", {"type": "echo", "enabled": "nope"}),
                                ("bus", {"enabled": 2})):
            with self.assertRaises(ConfigError) as caught:
                make_config(**{section: values})
            self.assertIn(f"{section}.enabled", str(caught.exception))


class TestGitHubAdminLogins(unittest.TestCase):
    def test_admin_logins_are_normalised_deduplicated_and_known(self):
        config = make_config(github={"login": "swarm-bot",
                                     "admin_logins": [" @Owner-GH ", "owner-gh", "Second"]})
        self.assertEqual(config.github.admin_logins, ["owner-gh", "second"])
        self.assertEqual(config.github.logins, [])      # never mistaken for swarm logins
        self.assertEqual(unknown_keys({"github": {"login": "swarm-bot",
                                                  "admin_logins": ["owner"]}}), [])

    def test_admin_logins_must_be_a_list_of_strings(self):
        for bad in ("owner", ["ok", 3], {"owner": True}):
            with self.assertRaises(ConfigError) as caught:
                make_config(github={"login": "swarm-bot", "admin_logins": bad})
            self.assertIn("github.admin_logins", str(caught.exception))


class TestNumbers(unittest.TestCase):

    def test_zero_is_not_silently_the_default(self):
        for key in ("timeout_seconds", "max_output_chars"):
            with self.assertRaises(ConfigError) as caught:
                make_config(adapter={"type": "echo", key: 0})
            self.assertIn(f"adapter.{key}", str(caught.exception))

    def test_numbers_and_defaults(self):
        adapter = make_config(adapter={"type": "echo", "timeout_seconds": "120",
                                       "reply_timeout_seconds": 0}).adapter
        self.assertEqual(adapter.timeout_seconds, 120)
        self.assertEqual(adapter.reply_timeout_seconds, 0)
        self.assertEqual(make_config().adapter.max_output_chars, 3500)

    def test_true_is_not_a_number(self):
        with self.assertRaises(ConfigError):
            make_config(adapter={"type": "echo", "timeout_seconds": True})
        with self.assertRaises(ConfigError) as caught:
            make_config(limits={"max_parallel_turns": True})
        self.assertIn("limits.max_parallel_turns", str(caught.exception))


class TestChatLink(unittest.TestCase):

    def test_a_copied_message_link_gives_the_group_id(self):
        for link in ("https://t.me/c/1234567890/1/2", "t.me/c/1234567890/55",
                     "https://t.me/c/1234567890"):
            config = make_config(agent={"home_channel_id": link})
            self.assertEqual(config.identity.home_channel_id, -1001234567890, link)

    def test_ids_still_work_and_other_links_are_errors(self):
        self.assertEqual(make_config(agent={"home_channel_id": "-1001234567890"})
                         .identity.home_channel_id, -1001234567890)
        with self.assertRaises(ConfigError):
            make_config(agent={"home_channel_id": "https://t.me/some_public_group"})


class TestUnknownKeys(unittest.TestCase):

    def test_misspelt_keys_are_named_with_a_suggestion(self):
        found = unknown_keys({"agent": {"admin_user": 1}, "adapter": {"timeout": 5},
                              "limits": {"max_parallel_turn": 2}, "buss": {},
                              "peers": {"Anyone": "AnyBot"}})
        self.assertEqual(found, [
            "buss: unknown key, ignored (did you mean bus?)",
            "agent.admin_user: unknown key, ignored (did you mean agent.admin_user_id?)",
            "adapter.timeout: unknown key, ignored (did you mean adapter.timeout_seconds?)",
            "limits.max_parallel_turn: unknown key, ignored "
            "(did you mean limits.max_parallel_turns?)",
        ])

    def test_the_loader_keeps_running_and_check_reports_them(self):
        with self.assertLogs("swarmly.telegram.config", level="WARNING"):
            config = make_config(adapter={"type": "echo", "timeot_seconds": 5})
        self.assertEqual(len(config.unknown_keys), 1)
        out = io.StringIO()
        with redirect_stdout(out):
            code = asyncio.run(cli._check(config))
        self.assertEqual(code, 1)
        self.assertIn("adapter.timeot_seconds: unknown key", out.getvalue())

    def test_handles_in_allowed_users_are_reported_and_ignored(self):
        with self.assertLogs("swarmly.telegram.config", level="WARNING"):
            config = make_config(agent={"allowed_users": ["@ana", 555]})
        self.assertEqual(len(config.unknown_keys), 1)
        self.assertIn("'ana' is a handle", config.unknown_keys[0])
        self.assertTrue(config.is_member(555, None, False))
        self.assertFalse(config.is_member(2, "ana", False))

    def test_a_complete_config_has_none(self):
        self.assertEqual(make_config().unknown_keys, [])


class TestGitHubTokenInCheck(unittest.TestCase):
    """`check` says whose token the agent's gh will use: a missing github.token_env falls back
    to the machine's own gh login (usually the owner), which used to go unnoticed."""

    def _check(self, env):
        config = make_config(github={"login": "swarm-bot", "token_env": "GH_TOKEN_UNIT_SWARM",
                                     "poll_minutes": 0})
        out = io.StringIO()
        with mock.patch.dict(os.environ, env, clear=False), redirect_stdout(out):
            if not env:
                os.environ.pop("GH_TOKEN_UNIT_SWARM", None)
            asyncio.run(cli._check(config))
        return out.getvalue()

    def test_a_missing_token_is_named_with_the_fallback(self):
        text = self._check({})
        self.assertIn("github          : @swarm-bot, token from GH_TOKEN_UNIT_SWARM (MISSING)", text)
        self.assertIn("acts as the account signed in on this machine", text)

    def test_a_present_token_is_reported_without_a_note(self):
        text = self._check({"GH_TOKEN_UNIT_SWARM": "ghp_" + "x" * 36})
        self.assertIn("token from GH_TOKEN_UNIT_SWARM (present)", text)
        self.assertNotIn("acts as the account signed in on this machine", text)
        self.assertNotIn("ghp_", text)

    def test_a_token_pasted_into_token_env_is_a_problem_and_never_printed(self):
        token = "ghp_" + "A1b2" * 9
        config = make_config(github={"login": "swarm-bot", "token_env": token,
                                     "poll_minutes": 0})
        problems = config.validate()
        self.assertTrue(any("holds a GitHub token" in p for p in problems), problems)
        out = io.StringIO()
        with redirect_stdout(out):
            code = asyncio.run(cli._check(config))
        self.assertEqual(code, 1)
        self.assertIn("holds a GitHub token", out.getvalue())
        self.assertNotIn(token, out.getvalue())

    def test_a_pasted_env_line_with_a_token_is_caught_too(self):
        config = make_config(github={"login": "swarm-bot", "poll_minutes": 0,
                                     "token_env": "GH_TOKEN=github_pat_" + "x" * 40})
        self.assertTrue(any("holds a GitHub token" in p for p in config.validate()))


if __name__ == "__main__":
    unittest.main()


class TestWebDashboardConfig(unittest.TestCase):
    """Issue #240: the local page is off unless the operator asks for it, and its port is checked."""

    def test_no_web_section_means_no_page_and_no_port(self):
        self.assertIsNone(make_config().web)

    def test_the_section_parses_enabled_and_port(self):
        web = make_config(web={"enabled": True, "port": 9123}).web
        self.assertTrue(web.enabled)
        self.assertEqual(web.port, 9123)
        # An absent key keeps the documented default: a port is still named, but nothing serves.
        self.assertEqual(make_config(web={"enabled": "false"}).web.port, 8787)

    def test_a_port_outside_the_range_is_refused_by_name(self):
        with self.assertRaises(ConfigError) as caught:
            make_config(web={"enabled": True, "port": 70000})
        self.assertIn("web.port", str(caught.exception))
        with self.assertRaises(ConfigError):
            make_config(web={"enabled": "maybe"})

    def test_the_mini_app_host_and_window_parse(self):
        web = make_config(web={"enabled": True, "public_host": "Swarm.Example.ts.net",
                               "init_max_age": 120, "read_max_age": 7200}).web
        self.assertEqual(web.public_host, "swarm.example.ts.net")     # a host, normalised
        self.assertEqual(web.init_max_age, 120.0)
        self.assertEqual(web.read_max_age, 7200.0)
        # Off by default: no public host, so the page stays local and asks for no initData.
        self.assertEqual(make_config(web={"enabled": True}).web.public_host, "")
        self.assertEqual(make_config(web={"enabled": True}).web.init_max_age, 300.0)
        # #445: reads outlive writes by default, so a page left open keeps polling.
        self.assertEqual(make_config(web={"enabled": True}).web.read_max_age, 86400.0)

    def test_a_url_where_a_host_belongs_is_refused_by_name(self):
        for wrong in ("https://swarm.example.ts.net", "http://x", "/dash"):
            with self.assertRaises(ConfigError) as caught:
                make_config(web={"enabled": True, "public_host": wrong})
            self.assertIn("web.public_host", str(caught.exception))

    def test_a_window_of_zero_is_refused_because_that_is_no_window(self):
        for key in ("init_max_age", "read_max_age"):
            for wrong in (0, -5):
                with self.assertRaises(ConfigError) as caught:
                    make_config(web={"enabled": True, key: wrong})
                self.assertIn("web.%s" % key, str(caught.exception))
