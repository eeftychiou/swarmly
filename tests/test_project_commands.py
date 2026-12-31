"""``/project`` is a command table, not one shared dispatch block (W7, #625).

Acceptance: every current subcommand maps to a handler and exactly one usage line; the help
line is generated from the table; the dispatcher calls the entry's handler; and registering a
new action touches only the table plus that handler. Behaviour is unchanged, so the other
project suites are the behaviour evidence -- this file is the structural red.
"""

from __future__ import annotations

import inspect
import tempfile
import unittest
from pathlib import Path

from tests.aio import run
from tests.test_state_store import Clock as StoreClock, FakeGroup
from tests.test_swarm_projects import _make_store_channel
from tests.test_telegram_channel import ADMIN_ID, event

#: The published surface at 51e010d, in the order the help line has always shown it.
CURRENT_ACTIONS = [
    "list", "new", "add", "bind", "unbind", "home", "home-coordination",
    "home_coordination", "clean-names", "clean_names",
    "placement-guard", "placement_guard",
    "home-placement", "home_placement",
    "speaker-icons", "speaker_icons",
    "approval-queue", "approval_queue",
    "archive-after", "effort-max", "max-effort", "effort_max",
    "rules", "memory",
    "pause", "resume",
    "archive", "restore",
    "disable", "enable", "assign", "unassign", "order", "remove", "import",
]

CURRENT_USAGE = (
    "Usage: /project list | /project new <name> [url] | "
    "/project bind <key> | /project unbind <key> | /project home <key> | "
    "/project home-coordination <key> on|off | "
    "/project clean-names <key> on|off | "
    "/project placement-guard <key> on|off | "
    "/project home-placement <key> on|off | "
    "/project speaker-icons <key> on|off | "
    "/project approval-queue <key> on|off | "
    "/project archive-after <key> [<closed-hours> <inactive-days>] | "
    "/project effort-max <key> [<level>|clear] | "
    "/project rules <key> [<text>|clear] | "
    "/project memory <key> [show <n>|restore <n>|reject <L1> ...] | /project pause <key> | "
    "/project resume <key> | /project archive <key> | /project restore <key> | "
    "/project disable <key> | /project enable <key> | "
    "/project assign <key> <bot> <role>[,<role>...] | "
    "/project unassign <key> <bot> | /project order <key> <bot> <bot> ... | "
    "/project remove <key> | /project import"
)


def action_table():
    """The module's table, or a clean assertion when it is missing (the structural red)."""
    from swarmly.telegram import channel as channel_mod

    table = getattr(channel_mod, "PROJECT_ACTIONS", None)
    if table is None:
        raise AssertionError("swarmly.telegram.channel.PROJECT_ACTIONS is missing")
    return table


def usage_line():
    from swarmly.telegram import channel as channel_mod

    helper = getattr(channel_mod, "project_usage", None)
    if helper is None:
        raise AssertionError("swarmly.telegram.channel.project_usage() is missing")
    return helper()


class ProjectCommandCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._workspace = tempfile.TemporaryDirectory()
        self.channel = _make_store_channel(
            tmp_dir=Path(self._tmp.name), group=FakeGroup(StoreClock()),
            workspace={"root": self._workspace.name})
        self.channel.is_coordinator = lambda **_kw: True
        run(self.channel.state_link.store.start())
        self._seq = 0

    def tearDown(self):
        self._tmp.cleanup()
        self._workspace.cleanup()

    def say(self, command: str) -> str:
        self._seq += 1
        return run(self.channel._handle_project(event(
            command, author_id=ADMIN_ID, username="admin", is_bot=False,
            thread_id=50, message_id=self._seq)))


class TestTheTable(ProjectCommandCase):
    def test_the_table_lists_every_current_subcommand(self):
        self.assertEqual(list(action_table()), CURRENT_ACTIONS)

    def test_every_entry_has_a_handler_and_exactly_one_usage_line(self):
        from swarmly.telegram.channel import AgentChannel

        seen = set()
        for action, entry in action_table().items():
            with self.subTest(action=action):
                self.assertTrue(
                    entry.usage == f"/project {action}"
                    or entry.usage.startswith(f"/project {action} "),
                    entry.usage)
                self.assertNotIn(entry.usage, seen)
                seen.add(entry.usage)
                handler = getattr(AgentChannel, entry.handler, None)
                self.assertIsNotNone(handler, f"no handler {entry.handler}")
                self.assertTrue(inspect.iscoroutinefunction(handler),
                                f"{entry.handler} is not a coroutine")

    def test_the_usage_line_is_generated_from_the_table(self):
        self.assertEqual(usage_line(), CURRENT_USAGE)
        self.assertEqual(self.say("/project"), CURRENT_USAGE)

    def test_the_dispatcher_calls_the_entrys_handler(self):
        for action, entry in action_table().items():
            calls = []

            async def spy(call, _calls=calls):
                _calls.append(list(call.args))
                return f"handled {action}"

            setattr(self.channel, entry.handler, spy)
            try:
                reply = self.say(f"/project {action}")
            finally:
                delattr(self.channel, entry.handler)
            with self.subTest(action=action):
                self.assertEqual(reply, f"handled {action}")
                self.assertEqual(calls, [[action]])

    def test_an_unknown_action_gets_the_table_usage_and_runs_no_handler(self):
        self.assertEqual(self.say("/project wizard"), usage_line())

    def test_a_new_action_is_one_entry_plus_its_handler(self):
        """The extension point the issue asks for: no edit to ``_handle_project``."""
        from swarmly.telegram.channel import AgentChannel, ProjectAction

        async def ping(self, _call):
            return "pong"

        setattr(AgentChannel, "_project_ping", ping)
        action_table()["ping"] = ProjectAction("/project ping", "_project_ping")
        try:
            self.assertEqual(self.say("/project ping"), "pong")
        finally:
            del action_table()["ping"]
            delattr(AgentChannel, "_project_ping")


if __name__ == "__main__":
    unittest.main()
