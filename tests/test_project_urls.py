"""Adding a project from a GitHub URL, with a derived key and a reachability check (#606).

Acceptance: the URL shapes below are parsed and the key derived; a duplicate key or repo is
refused; a repo the swarm's GitHub token cannot read comes back as a clear 404 naming the
account that needs access; tests are red first.
"""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from swarmly.state import keys as K
from swarmly.telegram.projects import parse_store_topics
from tests.aio import run
from tests.test_state_store import Clock as StoreClock, FakeGroup
from tests.test_swarm_projects import _make_store_channel
from tests.test_telegram_channel import ADMIN_ID, event

KEY = "app"
GITHUB = {"login": "swarm-bot", "token_env": "GH_TOKEN"}


class TestTheUrlShapes(unittest.TestCase):
    def test_every_shape_the_design_lists(self):
        from swarmly.telegram.projects import repo_owner_name
        cases = {
            "https://github.com/owner/repo": "owner/repo",
            "https://github.com/owner/repo.git": "owner/repo",
            "https://github.com/owner/repo/": "owner/repo",
            "https://github.com/owner/repo?tab=readme#top": "owner/repo",
            "http://github.com/owner/repo": "owner/repo",
            "git@github.com:owner/repo.git": "owner/repo",
            "git@github.com:owner/repo": "owner/repo",
            "ssh://git@github.com/owner/repo.git": "owner/repo",
            "owner/repo": "owner/repo",
            "owner/repo.git": "owner/repo",
        }
        for text, want in cases.items():
            self.assertEqual(repo_owner_name(text), want, text)
        for text in ("", "repo", "owner/repo/tree/main", "https://gitlab.com/owner/repo",
                     "git@gitlab.com:owner/repo.git", "owner/repo?x=1#y", "<>"):
            self.assertIsNone(repo_owner_name(text), text)

    def test_the_key_is_derived_from_the_repo_name(self):
        from swarmly.telegram.projects import project_key_for
        self.assertEqual(project_key_for("Owner/Swarmly"), "swarmly")
        self.assertEqual(project_key_for("owner/my_repo"), "my-repo")
        self.assertEqual(project_key_for("owner/web.app"), "web-app")
        self.assertEqual(project_key_for("owner/--Weird--Name--"), "weird-name")
        self.assertEqual(project_key_for("owner/ümlaut"), "mlaut")   # [a-z0-9-] only
        self.assertEqual(project_key_for("owner/---"), "project")    # never empty


class TestTheReachability(unittest.TestCase):
    def test_a_404_names_the_account_that_needs_access(self):
        from swarmly.telegram.projects import repo_readable
        with mock.patch("swarmly.github.client.GitHubClient.repo_readable",
                        return_value=(False, "not-found"), create=True):
            why = repo_readable("owner/private", login="swarm-bot")
        self.assertIn("404", why)
        self.assertIn("owner/private", why)
        self.assertIn("@swarm-bot", why)
        self.assertIn("cannot read", why)

    def test_a_readable_repo_has_no_reason(self):
        from swarmly.telegram.projects import repo_readable
        with mock.patch("swarmly.github.client.GitHubClient.repo_readable",
                        return_value=(True, ""), create=True):
            self.assertIsNone(repo_readable("owner/repo", login="swarm-bot"))

    def test_another_failure_is_not_reported_as_a_404(self):
        from swarmly.telegram.projects import repo_readable
        with mock.patch("swarmly.github.client.GitHubClient.repo_readable",
                        return_value=(False, "gh CLI not found on PATH"), create=True):
            why = repo_readable("owner/repo", login="swarm-bot")
        self.assertNotIn("404", why)
        self.assertIn("could not check", why)
        self.assertIn("gh CLI not found", why)

    def test_the_client_asks_for_the_repo_itself(self):
        from swarmly.github.client import GitHubClient
        client = GitHubClient(token_env="GH_TOKEN")
        with mock.patch.object(client, "_run", return_value=(0, "owner/repo\n", "")) as run_:
            self.assertEqual(client.repo_readable("owner/repo"), (True, ""))
        self.assertEqual(run_.call_args.args[0][:2], ["api", "repos/owner/repo"])
        for code, err, want in ((1, "gh: Not Found (HTTP 404)", "not-found"),
                                (1, "gh: rate limited", "gh: rate limited")):
            with mock.patch.object(client, "_run", return_value=(code, "", err)):
                self.assertEqual(client.repo_readable("owner/repo"), (False, want))


class AddCase(unittest.TestCase):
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

    def say(self, command: str, *, member: int = ADMIN_ID, thread_id=50) -> str:
        self._seq += 1
        return run(self.channel._handle_project(event(
            command, author_id=member, username="admin", is_bot=False,
            thread_id=thread_id, message_id=self._seq)))

    def new(self, text: str, *, reachable: str = None, **kw) -> str:
        with mock.patch("swarmly.telegram.channel.repo_readable", return_value=reachable,
                        create=True) as probe:
            reply = self.say(f"/project new {text}", **kw)
        self.probe = probe
        return reply

    def record(self, key: str = KEY):
        return self.channel.state_link.store.read(K.project(key))


class TestAddingFromAUrl(AddCase):
    def test_a_url_with_a_name_writes_the_record_with_no_members(self):
        reply = self.new("swarmly https://github.com/org/swarmly.git")
        self.assertIn("Project 'swarmly' created", reply)
        self.assertIn("state=active", reply)
        record = self.record("swarmly")
        self.assertIsNotNone(record)
        self.assertEqual(record.get("repo"), "org/swarmly")
        self.assertEqual(record.get("state"), "active")
        self.assertEqual(record.get("members"), {})

    def test_the_name_is_the_key_even_when_the_repo_name_differs(self):
        reply = self.new("my-web owner/webapp")
        self.assertIn("Project 'my-web' created", reply)
        self.assertEqual(self.record("my-web").get("repo"), "owner/webapp")
        self.assertIsNone(self.record("webapp"))

    def test_new_does_not_bind_the_adding_topic(self):
        self.new("webapp owner/webapp")
        record = self.record("webapp")
        self.assertEqual(parse_store_topics(record.get("topics")), [])

    def test_a_name_followed_by_a_repo_uses_that_name_and_repo(self):
        reply = self.new("legacy owner/legacy")
        self.assertIn("Project 'legacy' created", reply)
        self.assertEqual(self.record("legacy").get("repo"), "owner/legacy")

    def test_the_configured_account_is_asked(self):
        self.new("webapp owner/webapp")
        self.assertTrue(self.probe.called)
        self.assertEqual(self.probe.call_args.kwargs.get("login"), "swarm-bot")
        self.assertEqual(self.probe.call_args.args[0], "owner/webapp")

    def test_a_bad_url_is_refused_and_nothing_is_written(self):
        reply = self.new("repo https://gitlab.com/owner/repo")
        self.assertIn("Invalid repo", reply)
        self.assertIsNone(self.record("repo"))

    def test_a_duplicate_key_is_refused(self):
        self.new("webapp owner/webapp")
        reply = self.new("webapp owner/other")
        self.assertIn("Project 'webapp' already exists", reply)
        self.assertEqual(self.record("webapp").get("repo"), "owner/webapp")
        self.assertIsNone(self.record("other"))

    def test_the_add_alias_refuses_a_duplicate_name(self):
        self.new("webapp owner/webapp")
        reply = self.say("/project add webapp someone/webapp")
        self.assertIn("Project 'webapp' already exists", reply)
        self.assertEqual(self.record("webapp").get("repo"), "owner/webapp")

    def test_a_duplicate_repo_is_refused_under_another_name(self):
        self.new("webapp owner/webapp")
        reply = self.new("second https://github.com/Owner/Webapp.git")
        self.assertIn("already project 'webapp'", reply)
        self.assertIsNone(self.record("second"))

    def test_an_unreachable_repo_is_a_clear_404_and_writes_nothing(self):
        reply = self.new(
            "private owner/private",
            reachable=("GitHub answers 404 for owner/private: the GitHub token for "
                       "@swarm-bot cannot read it. Add that account to the repo."))
        self.assertIn("404", reply)
        self.assertIn("@swarm-bot", reply)
        self.assertIsNone(self.record("private"))

    def test_concurrent_creates_of_one_repo_leave_exactly_one_project(self):
        """#616 QA: two creates of the same repo under different names must not both land."""
        async def go():
            return await asyncio.gather(
                self.channel._handle_project(event(
                    "/project new one org/race", author_id=ADMIN_ID, username="admin",
                    is_bot=False, thread_id=50, message_id=101)),
                self.channel._handle_project(event(
                    "/project new two org/race", author_id=ADMIN_ID, username="admin",
                    is_bot=False, thread_id=50, message_id=102)),
            )

        with mock.patch("swarmly.telegram.channel.repo_readable", return_value=None):
            first, second = run(go())
        self.assertEqual(sum("created" in (reply or "") for reply in (first, second)), 1,
                         (first, second))
        self.assertEqual(sum("already project" in (reply or "") for reply in (first, second)),
                         1, (first, second))
        found = [key for key in ("one", "two") if self.record(key) is not None]
        self.assertEqual(len(found), 1, found)

    def test_a_non_admin_cannot_create(self):
        reply = self.new("webapp owner/webapp", member=9876543210)
        self.assertIn("only the admin", reply)
        self.assertIsNone(self.record("webapp"))

    def test_without_a_github_account_the_reachability_check_is_skipped(self):
        self.channel.config.github = None
        reply = self.new("webapp owner/webapp")
        self.assertIn("Project 'webapp' created", reply)
        self.assertFalse(self.probe.called)


if __name__ == "__main__":
    unittest.main()
