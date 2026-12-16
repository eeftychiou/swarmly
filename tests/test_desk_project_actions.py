"""Project actions from the desk's page (4.6, #610).

Acceptance: each project action from the page writes the store, under the same gates as the
desk's 3.1 actions (the page's verified admin login). Add/assign/unassign/order are the 4.2/
4.4 actions; pause/resume/archive carry #607's states (§5.1). The desk is otherwise a
read-only reader, so the write is a narrow ``project/``-only door (tested here).
"""

from __future__ import annotations

import unittest
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import mock

from swarmly.state import keys as K
from swarmly.telegram import webui
from swarmly.telegram.desk.actions import DeskActions
from swarmly.telegram.state_link import ChannelIO, ReadOnlyStoreError
from tests.aio import run
from tests.test_desk_actions import DeskPageCase
from tests.test_desk_web import desk_config, real_state


class DeskProjectCase(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = real_state(self.tmp.name)
        run(self.state.start())
        self.actions = DeskActions(desk_config(self.tmp.name), state=self.state)
        self.store = self.state.link.store

    def act(self, **body):
        return run(self.actions.act(body))

    def record(self, key):
        return self.store.read(K.project(key))

    def members(self, key):
        return (self.record(key) or {}).get("members")


class TestTheActionsWriteTheStore(DeskProjectCase):
    def test_add_derives_the_key_and_writes_the_record(self):
        answer = self.act(action="project.add",
                          value="https://github.com/org/swarmly.git")
        self.assertTrue(answer["ok"], answer)
        record = self.record("swarmly")
        self.assertIsNotNone(record)
        self.assertEqual(record.get("repo"), "org/swarmly")
        self.assertEqual(record.get("state"), "active")
        self.assertEqual(record.get("members"), {})

    def test_an_explicit_key_and_duplicates(self):
        self.assertTrue(self.act(action="project.add", value="org/app my-app")["ok"])
        self.assertEqual(self.record("my-app").get("repo"), "org/app")
        duplicate = self.act(action="project.add", value="org/other my-app")
        self.assertFalse(duplicate["ok"])
        self.assertIn("already exists", duplicate["text"])
        same_repo = self.act(action="project.add", value="org/app second")
        self.assertFalse(same_repo["ok"])
        self.assertIn("already project 'my-app'", same_repo["text"])

    def test_assign_keeps_the_member_order_and_writes_roles(self):
        self.act(action="project.add", value="org/app")
        self.assertTrue(self.act(action="project.assign", target="app",
                                 value="Claudebot coordinator")["ok"])
        self.assertTrue(self.act(action="project.assign", target="app",
                                 value="Codex developer,qa-tester")["ok"])
        self.assertEqual(self.members("app"), {
            "Claudebot": {"roles": ["coordinator"]},
            "Codex": {"roles": ["developer", "qa-tester"]},
        })
        self.assertEqual(list(self.members("app")), ["Claudebot", "Codex"])

    def test_unassign_and_order(self):
        self.act(action="project.add", value="org/app")
        for bot, roles in (("Claudebot", "coordinator"), ("Codex", "developer"),
                           ("Reasonix", "qa-tester")):
            self.act(action="project.assign", target="app", value=f"{bot} {roles}")
        self.assertTrue(self.act(action="project.order", target="app",
                                 value="Reasonix Claudebot Codex")["ok"])
        self.assertEqual(list(self.members("app")), ["Reasonix", "Claudebot", "Codex"])
        self.assertTrue(self.act(action="project.unassign", target="app",
                                 value="Codex")["ok"])
        self.assertEqual(list(self.members("app")), ["Reasonix", "Claudebot"])

    def test_pause_resume_and_archive_write_state_and_enabled(self):
        self.act(action="project.add", value="org/app")
        self.act(action="project.assign", target="app", value="Claudebot coordinator")

        paused = self.act(action="project.pause", target="app")
        self.assertTrue(paused["ok"], paused)
        record = self.record("app")
        self.assertEqual(record.get("state"), "paused")
        self.assertFalse(record.get("enabled"))
        self.assertEqual(record.get("repo"), "org/app")
        self.assertEqual(record.get("members"), {"Claudebot": {"roles": ["coordinator"]}})

        resumed = self.act(action="project.resume", target="app")
        self.assertTrue(resumed["ok"], resumed)
        self.assertEqual(self.record("app").get("state"), "active")
        self.assertTrue(self.record("app").get("enabled"))

        archived = self.act(action="project.archive", target="app")
        self.assertTrue(archived["ok"], archived)
        self.assertEqual(self.record("app").get("state"), "archived")
        self.assertFalse(self.record("app").get("enabled"))

        # #607: resume is the way back from archive too, so the page needs no `restore`.
        reopened = self.act(action="project.resume", target="app")
        self.assertTrue(reopened["ok"], reopened)
        self.assertEqual(self.record("app").get("state"), "active")
        self.assertTrue(self.record("app").get("enabled"))

    def test_the_state_actions_refuse_an_unknown_project(self):
        for action in ("project.pause", "project.resume", "project.archive"):
            answer = self.act(action=action, target="nope")
            self.assertFalse(answer["ok"], action)
            self.assertIn("Unknown project 'nope'", answer["text"], action)


class TestTheRulesMatchTheCommand(DeskProjectCase):
    def setUp(self):
        super().setUp()
        self.act(action="project.add", value="org/app")
        self.act(action="project.assign", target="app", value="Claudebot coordinator")

    def test_second_coordinator_and_the_forbidden_pair_are_refused(self):
        second = self.act(action="project.assign", target="app", value="Codex coordinator")
        self.assertFalse(second["ok"])
        self.assertIn("Cannot assign coordinator", second["text"])
        pair = self.act(action="project.assign", target="app",
                        value="Codex coordinator,developer")
        self.assertFalse(pair["ok"])
        self.assertIn("Cannot assign", pair["text"])
        self.assertEqual(list(self.members("app")), ["Claudebot"])

    def test_the_only_coordinator_cannot_be_unassigned(self):
        answer = self.act(action="project.unassign", target="app", value="Claudebot")
        self.assertFalse(answer["ok"])
        self.assertIn("only coordinator", answer["text"])

    def test_unknown_key_role_and_malformed_values_are_refused(self):
        for body, phrases in (
                ({"action": "project.assign", "target": "nope", "value": "Codex developer"},
                 ("Unknown project",)),
                ({"action": "project.assign", "target": "app", "value": "Codex wizard"},
                 ("Unknown role 'wizard'",)),
                ({"action": "project.assign", "target": "app", "value": "Codex"},
                 ("Usage: assign",)),
                ({"action": "project.order", "target": "app", "value": "Nobody"},
                 ("Cannot set the order",)),
                ({"action": "project.add", "value": "https://gitlab.com/o/r"},
                 ("Invalid repo",))):
            answer = self.act(**body)
            self.assertFalse(answer["ok"], body)
            for phrase in phrases:
                self.assertIn(phrase, answer["text"], body)

    def test_a_bot_control_still_takes_the_control_note_path(self):
        answer = self.act(action="bot.pause", target="Claudebot")
        self.assertFalse(answer["ok"])              # no send_note wired in this test
        self.assertNotIn("project", answer.get("action", ""))


class TestTheWriteDoorIsNarrow(DeskProjectCase):
    def test_admin_write_refuses_anything_but_a_project(self):
        with self.assertRaises(ReadOnlyStoreError):
            run(self.state.link.admin_write(K.topic(5), {"x": 1}))
        with self.assertRaises(ReadOnlyStoreError):
            run(self.state.link.admin_write(K.quarantine("Codex"), {"reason": "x"}))

    def test_admin_write_refuses_a_key_that_is_not_one_project_segment(self):
        # The door's own invariant, whatever the caller already checks (review, #618).
        for bad in (K.project(""), "project/a/b", "project/../Codex"):
            with self.assertRaises(ReadOnlyStoreError, msg=bad):
                run(self.state.link.admin_write(bad, {"x": 1}))
        written = run(self.state.link.admin_write(K.project("app"), {"repo": "org/app"}))
        self.assertTrue(written.applied, written)
        self.assertEqual(self.record("app").get("repo"), "org/app")

    def test_the_read_only_guard_opens_only_inside_writable(self):
        io = ChannelIO(SimpleNamespace(), read_only=True)
        with self.assertRaises(ReadOnlyStoreError):
            io._write_guard()

        async def inside():
            async with io.writable():
                io._write_guard()                   # allowed for one admin write

        run(inside())
        with self.assertRaises(ReadOnlyStoreError):
            io._write_guard()                       # and closed again

    def test_the_page_offers_the_project_actions(self):
        view = self.actions.controls()
        rows = {row["action"]: row for row in view["controls"]}
        for action in ("project.add", "project.assign", "project.unassign",
                       "project.order", "project.pause", "project.resume",
                       "project.archive"):
            self.assertIn(action, rows)
            self.assertFalse(rows[action]["self_only"])
        self.assertEqual(rows["project.add"]["where"], "projects")
        self.assertEqual(rows["project.assign"]["where"], "project")
        # The state actions need the card's key and nothing typed.
        for action in ("project.pause", "project.resume", "project.archive"):
            self.assertEqual(rows[action]["where"], "project")
            self.assertEqual(rows[action]["typed"], "")
            self.assertFalse(rows[action]["confirm"])
        # The page draws them where the thing they change is.
        self.assertIn('controlsFor(pageState, "project"', webui.APP_JS)
        self.assertIn('controlsFor(state, "projects"', webui.APP_JS)


class TestAddChecksTheRepoLikeTheCommand(DeskProjectCase):
    """§5.4 parity: with a ``desk.github`` identity, add refuses a repo it cannot read."""

    def setUp(self):
        super().setUp()
        self.actions = DeskActions(
            desk_config(self.tmp.name, github={"login": "swarm-bot"}),
            state=self.state)
        self.seen = []
        self.problem = None

        def probe(repo, *, token_env="GH_TOKEN", login=""):
            self.seen.append((repo, token_env, login))
            return self.problem

        patcher = mock.patch("swarmly.telegram.desk.actions.repo_readable",
                             side_effect=probe)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_repo_the_account_cannot_read_is_refused_and_not_written(self):
        self.problem = ("GitHub answers 404 for org/private: the GitHub token for "
                        "@swarm-bot cannot read it.")
        answer = self.act(action="project.add", value="https://github.com/org/private")
        self.assertFalse(answer["ok"], answer)
        self.assertIn("404", answer["text"])
        self.assertIsNone(self.record("private"))
        self.assertEqual(self.seen, [("org/private", "GH_TOKEN", "swarm-bot")])

    def test_a_readable_repo_is_added(self):
        answer = self.act(action="project.add", value="org/app")
        self.assertTrue(answer["ok"], answer)
        self.assertEqual(self.seen, [("org/app", "GH_TOKEN", "swarm-bot")])

    def test_a_token_env_is_honoured(self):
        self.actions = DeskActions(
            desk_config(self.tmp.name,
                        github={"login": "swarm-bot", "token_env": "SWARM_GH"}),
            state=self.state)
        self.assertTrue(self.act(action="project.add", value="org/app")["ok"])
        self.assertEqual(self.seen, [("org/app", "SWARM_GH", "swarm-bot")])

    def test_no_github_identity_means_no_probe(self):
        self.actions = DeskActions(desk_config(self.tmp.name), state=self.state)
        self.assertTrue(self.act(action="project.add", value="org/app")["ok"])
        self.assertEqual(self.seen, [])


class TestThePageGate(DeskPageCase):
    def test_a_project_action_without_the_admin_login_is_refused(self):
        with self.running() as app:
            status, answer = self.post(app, "", {"action": "project.add",
                                                 "value": "org/app"})
            self.assertEqual(status, 403)
            self.assertEqual(answer["refused"], "auth")
        self.assertIsNone(self.state.link.store.read(K.project("app")))

    def test_add_and_assign_from_the_page_write_the_store(self):
        with self.running() as app:
            token = self.token(app)
            status, added = self.post(app, token, {"action": "project.add",
                                                   "value": "org/app"})
            self.assertEqual(status, 200)
            self.assertTrue(added["ok"], added)
            self.assertTrue(self.post(app, token, {
                "action": "project.assign", "target": "app",
                "value": "Claudebot coordinator"})[1]["ok"])
        record = self.state.link.store.read(K.project("app"))
        self.assertEqual(record.get("repo"), "org/app")
        self.assertEqual(record.get("members"),
                         {"Claudebot": {"roles": ["coordinator"]}})


if __name__ == "__main__":
    unittest.main()
