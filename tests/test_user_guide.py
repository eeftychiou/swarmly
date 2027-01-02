"""#831: the packaged user guide, the per-turn guide line and /help."""

from __future__ import annotations

import importlib
import importlib.util
import tempfile
import unittest
from importlib import resources
from pathlib import Path

try:
    import tomllib
except ImportError:                                      # Python 3.10
    import tomli as tomllib

from swarmly.telegram import poll
from swarmly.telegram.adapters import EchoAdapter
from swarmly.telegram.adapters.base import AdapterReply
from swarmly.telegram.commands import MENU_COMMANDS, is_command_reply
from tests.aio import run
from tests.test_telegram_channel import ADMIN_ID, event, make_channel, make_config

ROOT = Path(__file__).resolve().parents[1]
COMMANDS_PAGE = ROOT / "docs" / "telegram" / "COMMANDS.md"
GUIDE_PACKAGE = "swarmly.telegram.guide"


def guide_module():
    return importlib.import_module(GUIDE_PACKAGE)


class Recording(EchoAdapter):
    def __init__(self):
        super().__init__("Hermes")
        self.texts = []

    async def respond(self, message):
        self.texts.append(message.text or "")
        return AdapterReply(text="ok")


class GuidePackageTests(unittest.TestCase):
    def test_the_guide_package_is_shipped(self):
        self.assertIsNotNone(importlib.util.find_spec(GUIDE_PACKAGE),
                             "swarmly.telegram.guide is not a package in the build")

    def test_importlib_resources_finds_the_guide(self):
        self.assertIsNotNone(importlib.util.find_spec(GUIDE_PACKAGE),
                             "swarmly.telegram.guide is not a package in the build")
        found = resources.files(GUIDE_PACKAGE).joinpath("user-guide.md")
        self.assertTrue(found.is_file())
        text = found.read_text(encoding="utf-8")
        self.assertIn("## Create a project", text)
        self.assertIn("## List all projects", text)

    def test_the_guide_path_is_absolute_and_resolved_from_the_package(self):
        guide = guide_module()
        resolved = Path(guide.guide_path())
        self.assertTrue(resolved.is_absolute(), resolved)
        self.assertTrue(resolved.is_file(), resolved)
        self.assertEqual(resolved.name, "user-guide.md")
        self.assertEqual(resolved.resolve(), resolved)
        self.assertEqual(resolved.parent, Path(guide.__file__).resolve().parent)

    def test_pyproject_ships_the_guide_in_the_wheel(self):
        data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        package_data = data["tool"]["setuptools"].get("package-data", {})
        self.assertIn("swarmly.telegram.guide", package_data)
        self.assertIn("*.md", package_data["swarmly.telegram.guide"])

    def test_a_turn_brief_carries_the_guide_rule(self):
        with tempfile.TemporaryDirectory() as tmp:
            adapter = Recording()
            channel = make_channel(make_config(adapter={"type": "echo", "cwd": tmp}),
                                   adapter=adapter)
            run(channel.handle_event(event(
                "@HermesBot how do I create a project?", author_id=ADMIN_ID,
                username="admin", is_bot=False, message_id=1)))
            brief = adapter.texts[0]
        self.assertIn("Swarmly user guide: ", brief)
        self.assertIn("for questions on how to use the swarm, read the guide and answer "
                      "from it; cite the command", brief)

    def test_guide_covers_the_required_answers(self):
        guide = guide_module()
        text = guide.read_guide()
        for needle in ("/project new", "/project list", "/topic new", "/where", "/status",
                       "/cleanup", "/role", "Verdict:", "QA:", "Security:", "/approve",
                       "/monitor", "monitor_turns_per_hour", "/model", "/reasoning",
                       "/scratch_days", "QUICKSTART", "JOIN", "UPGRADE"):
            self.assertIn(needle, text, needle)
        projects = guide.help_reply(["projects"])
        self.assertIn("Create a project", projects)
        self.assertIn("List all projects", projects)
        self.assertIn("/project new", projects)
        self.assertIn("/project list", projects)


class GuideSyncTests(unittest.TestCase):
    def setUp(self):
        self.guide = guide_module()

    def test_the_shipped_guide_is_in_sync_with_commands_and_menu(self):
        problems = self.guide.sync_problems(
            self.guide.entries(), self.guide.read_guide(),
            COMMANDS_PAGE.read_text(encoding="utf-8"), MENU_COMMANDS)
        self.assertEqual(problems, [])

    def test_a_guide_command_missing_from_the_commands_page_is_reported(self):
        text = "## Unknown\n- Keywords: unknown\n- Commands: `/bogus`\n"
        problems = self.guide.sync_problems(
            self.guide.parse_entries(text, source="x.md"), text,
            "| `/status` | state |", [("status", "state")])
        self.assertTrue(any("/bogus" in p and "COMMANDS.md" in p for p in problems), problems)

    def test_a_menu_command_without_a_guide_entry_is_reported(self):
        text = "## Status\n- Keywords: status\n- Commands: `/status`\n"
        problems = self.guide.sync_problems(
            self.guide.parse_entries(text, source="x.md"), text,
            "`/status` `/help`", [("status", "state"), ("help", "help")])
        self.assertTrue(any("/help has no guide entry" in p for p in problems), problems)

    def test_an_entry_marked_internal_is_reported(self):
        text = "## Hidden\n- Internal: true\n- Commands: `/status`\n"
        entries = self.guide.parse_entries(text, source="x.md")
        self.assertTrue(entries[0].internal)
        problems = self.guide.sync_problems(
            entries, text, "`/status`", [("status", "state")])
        self.assertTrue(any("marked internal" in p and "Hidden" in p for p in problems),
                        problems)


class HelpCommandTests(unittest.TestCase):
    def setUp(self):
        self.guide = guide_module()

    def _channel(self, tmp):
        adapter = Recording()
        channel = make_channel(make_config(adapter={"type": "echo", "cwd": tmp}),
                               adapter=adapter)
        return channel, adapter

    def test_help_lists_matching_entries_and_commands_without_a_model_turn(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel, adapter = self._channel(tmp)
            run(channel.handle_event(event("/help@HermesBot projects", author_id=ADMIN_ID,
                                           username="admin", is_bot=False, message_id=1)))
            self.assertEqual(adapter.texts, [])
            reply = channel._test_sender.last
            self.assertIn(self.guide.guide_path(), reply)
            self.assertIn("List all projects", reply)
            self.assertIn("/project list", reply)
            self.assertTrue(is_command_reply(reply), reply)

    def test_help_without_matches_names_the_guide_and_a_hint(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel, adapter = self._channel(tmp)
            run(channel.handle_event(event("/help@HermesBot zzzznomatch", author_id=ADMIN_ID,
                                           username="admin", is_bot=False, message_id=1)))
            self.assertEqual(adapter.texts, [])
            reply = channel._test_sender.last
            self.assertIn(self.guide.guide_path(), reply)
            self.assertIn("No guide entry matches", reply)
            self.assertTrue(is_command_reply(reply), reply)

    def test_bare_help_is_answered_by_the_coordinator(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel, adapter = self._channel(tmp)
            channel._answers_for_swarm = lambda: True
            run(channel.handle_event(event("/help", author_id=ADMIN_ID, username="admin",
                                           is_bot=False, message_id=1)))
            self.assertEqual(adapter.texts, [])
            self.assertEqual(len(channel._test_sender.sent), 1,
                             "bare /help must stay one message")
            reply = channel._test_sender.last
            self.assertIn("Create a project", reply)
            self.assertIn(self.guide.guide_path(), reply)
            self.assertNotIn("`/", reply, "bare /help is the title index, no command lines")
            self.assertNotIn(": `", reply)
            self.assertNotIn("/help ", reply)


class GuideInTurnBriefTests(unittest.TestCase):
    def setUp(self):
        self.guide = guide_module()

    def test_a_channel_turn_from_another_cwd_carries_the_installed_guide(self):
        with tempfile.TemporaryDirectory() as tmp:
            adapter = Recording()
            channel = make_channel(make_config(adapter={"type": "echo", "cwd": tmp}),
                                   adapter=adapter)
            run(channel.handle_event(event(
                "@HermesBot how do I create a project and list all projects?",
                author_id=ADMIN_ID, username="admin", is_bot=False, message_id=7)))
            self.assertEqual(len(adapter.texts), 1)
            brief = adapter.texts[0]
            self.assertIn(self.guide.guide_path(), brief)
            self.assertIn("for questions on how to use the swarm, read the guide and answer "
                          "from it; cite the command", brief)
            self.assertNotIn(str(Path(tmp) / "user-guide.md"), brief)
            self.assertNotIn("## Create a project", brief)       # the guide itself is not pasted

    def test_a_bus_turn_brief_carries_the_guide(self):
        message = poll._bus_incoming("please review #1", "Codex", make_config(), "")
        self.assertIn(self.guide.guide_path(), message.text)
        self.assertIn("for questions on how to use the swarm, read the guide and answer "
                      "from it; cite the command", message.text)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
