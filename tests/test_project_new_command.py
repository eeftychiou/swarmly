"""Creating a project with ``/project new`` and its ``/project add`` alias (#816).

Acceptance: ``/project new <name> [url]`` creates a project with no agents (empty member
list), ``/project add`` is an alias of it, the help text names the new command, and without
a URL the project is local-only. Both spellings are covered.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from swarmly.state import keys as K
from swarmly.telegram.commands import is_command_reply
from tests.aio import run
from tests.test_state_store import Clock as StoreClock, FakeGroup
from tests.test_swarm_projects import _make_store_channel
from tests.test_telegram_channel import ADMIN_ID, event

GITHUB = {"login": "swarm-bot", "token_env": "GH_TOKEN"}


class ProjectNewCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._workspace = tempfile.TemporaryDirectory()
        self.channel = _make_store_channel(
            tmp_dir=Path(self._tmp.name), group=FakeGroup(StoreClock()),
            workspace={"root": self._workspace.name},
            extra={"github": dict(GITHUB)})
        self.channel.is_coordinator = lambda **_kw: True
        run(self.channel.state_link.store.start())
        run(self.channel.state_link.store.claim_lease(10 ** 6))
        self._seq = 0

    def tearDown(self):
        self._tmp.cleanup()
        self._workspace.cleanup()

    def say(self, command: str, *, member: int = ADMIN_ID) -> str:
        self._seq += 1
        with mock.patch("swarmly.telegram.channel.repo_readable", return_value=None):
            return run(self.channel._handle_project(event(
                command, author_id=member, username="admin", is_bot=False,
                thread_id=50, message_id=self._seq)))

    def record(self, key: str):
        return self.channel.state_link.store.read(K.project(key))


class TestNewCreatesAnEmptyProject(ProjectNewCase):
    def test_new_creates_the_named_project_with_no_members(self):
        reply = self.say("/project new presshub eeftychiou/presshub")
        self.assertIn("Project 'presshub' created", reply)
        self.assertIn("/project assign presshub <bot> <role>", reply)
        self.assertTrue(is_command_reply(reply))
        record = self.record("presshub")
        self.assertIsNotNone(record)
        self.assertEqual(record.get("members"), {})
        self.assertEqual(record.get("repo"), "eeftychiou/presshub")
        self.assertEqual(record.get("folder"), "presshub")
        self.assertEqual(record.get("topics"), [])

    def test_add_is_an_alias_of_new(self):
        reply = self.say("/project add presshub eeftychiou/presshub")
        self.assertIn("Project 'presshub' created", reply)
        self.assertIn("/project assign presshub <bot> <role>", reply)
        record = self.record("presshub")
        self.assertIsNotNone(record)
        self.assertEqual(record.get("members"), {})
        self.assertEqual(record.get("repo"), "eeftychiou/presshub")
        self.assertEqual(record.get("folder"), "presshub")

    def test_the_name_is_the_key_and_folder_even_when_the_repo_name_differs(self):
        reply = self.say("/project new site https://github.com/org/webapp.git")
        self.assertIn("Project 'site' created", reply)
        record = self.record("site")
        self.assertEqual(record.get("repo"), "org/webapp")
        self.assertEqual(record.get("folder"), "site")
        self.assertIsNone(self.record("webapp"))

    def test_add_no_longer_accepts_the_old_repo_first_order(self):
        reply = self.say("/project add eeftychiou/presshub")
        self.assertIn("Invalid project name", reply)
        self.assertIsNone(self.record("presshub"))
        self.assertIsNone(self.record("eeftychiou/presshub"))

    def test_without_a_url_the_project_is_local_only(self):
        reply = self.say("/project new presshub")
        self.assertIn("Project 'presshub' created", reply)
        self.assertIn("local-only", reply)
        self.assertIn("/project assign presshub <bot> <role>", reply)
        self.assertTrue(is_command_reply(reply))
        record = self.record("presshub")
        self.assertIsNotNone(record)
        self.assertEqual(record.get("members"), {})
        self.assertEqual(record.get("repo"), "")
        self.assertEqual(record.get("folder"), "presshub")
        project = self.channel.router.project_named("presshub")
        self.assertIsNotNone(project)
        self.assertEqual(project.key, "presshub")
        listed = self.say("/project list")
        self.assertIn("presshub", listed)
        self.assertIn("repo=(none)", listed)

    def test_two_local_only_projects_do_not_collide_on_an_empty_repo(self):
        self.assertIn("created", self.say("/project new one"))
        reply = self.say("/project new two")
        self.assertIn("Project 'two' created", reply)
        self.assertIsNotNone(self.record("one"))
        self.assertIsNotNone(self.record("two"))

    def test_usage_names_new_and_add_is_an_alias(self):
        from swarmly.telegram.channel import PROJECT_ACTIONS, project_usage
        self.assertIn("new", PROJECT_ACTIONS)
        self.assertIn("add", PROJECT_ACTIONS)
        self.assertEqual(PROJECT_ACTIONS["add"].handler, PROJECT_ACTIONS["new"].handler)
        usage = project_usage()
        self.assertIn("/project new <name> [url]", usage)
        self.assertNotIn("/project add", usage)
        self.assertEqual(self.say("/project"), usage)

    def test_missing_or_extra_arguments_get_the_new_usage(self):
        self.assertIn("Usage: /project new <name> [url]", self.say("/project new"))
        self.assertIn("Usage: /project new <name> [url]",
                      self.say("/project new one two three"))

    def test_new_refuses_an_invalid_name(self):
        for bad in ("Bad_Name", "UPPER", "has.dot", "_scratch", "..", "has/slash"):
            with self.subTest(name=bad):
                reply = self.say(f"/project new {bad} org/app")
                self.assertIn("Invalid project name", reply)
                self.assertIsNone(self.record(bad))

    def test_new_refuses_a_duplicate_name(self):
        self.say("/project new presshub owner/one")
        reply = self.say("/project new presshub owner/two")
        self.assertIn("Project 'presshub' already exists", reply)
        self.assertEqual(self.record("presshub").get("repo"), "owner/one")

    def test_new_refuses_a_duplicate_repo_under_another_name(self):
        self.say("/project new presshub owner/presshub")
        reply = self.say("/project new site owner/presshub")
        self.assertIn("already project 'presshub'", reply)
        self.assertIsNone(self.record("site"))

    def test_new_refuses_a_bad_url(self):
        reply = self.say("/project new presshub https://gitlab.com/owner/repo")
        self.assertIn("Invalid repo", reply)
        self.assertIsNone(self.record("presshub"))

    def test_a_non_admin_cannot_create(self):
        reply = self.say("/project new presshub owner/presshub", member=9876543210)
        self.assertIn("only the admin", reply)
        self.assertIsNone(self.record("presshub"))

    def test_a_local_only_project_is_not_polled_by_github(self):
        from swarmly.github.watch import GitHubWatcher
        self.say("/project new presshub")
        self.channel.config.github.poll_minutes = 5
        self.channel.lease_fence = lambda: True
        client = mock.MagicMock()
        client.notifications.return_value = []
        watcher = GitHubWatcher(
            self.channel.config, client=client,
            state_path=Path(self._tmp.name) / "gh.json", channel=self.channel)
        outcome = run(watcher.poll_once())
        self.assertEqual(outcome.polled_repos, [])
        client.notifications.assert_not_called()


if __name__ == "__main__":
    unittest.main()
