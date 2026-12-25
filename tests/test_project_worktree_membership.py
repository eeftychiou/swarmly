"""#837: worktree setup never runs for non-members and clones a member's missing checkout."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from swarmly.telegram.config import ProjectSettings
from swarmly.telegram.projects import ProjectRouter
from tests.aio import run
from tests.test_telegram_channel import ADMIN_ID, GROUP, event, make_channel, make_config

PARALLEL = {"max_parallel_turns": 2}


def fake_git(calls):
    """A sandbox git: clone creates the checkout, worktree add creates the topic copy."""
    def git(path, *args, **kwargs):
        calls.append((Path(path), args))
        if args and args[0] == "clone":
            target = Path(path) / args[-1]
            target.mkdir(parents=True, exist_ok=True)
            (target / ".git" / "info").mkdir(parents=True, exist_ok=True)
            return 0, ""
        if args and args[0] == "worktree" and len(args) >= 3 and args[1] == "add":
            target = Path(path) / args[2]
            target.mkdir(parents=True, exist_ok=True)
            (target / ".git").write_text("gitdir: fake\n", encoding="utf-8")
            return 0, ""
        return 0, ""
    return git


class TestProjectWorktreeMembership(unittest.TestCase):
    def _channel(self, root: Path, members: dict):
        cfg = make_config(
            adapter={"type": "echo", "cwd": str(root)},
            limits=PARALLEL,
            projects={"app": {"repo": "org/app", "topics": [12], "worktrees": True,
                              "members": members}},
        )
        channel = make_channel(cfg)
        calls = []
        channel._sandbox_git = lambda: fake_git(calls)
        return channel, calls

    def test_a_nonmember_gets_no_clone_no_worktree_and_no_turn_folder(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            channel, calls = self._channel(
                root, {"Claudebot": {"roles": ["coordinator"]}})
            self.assertEqual(channel._nonmember_topic(GROUP, 12), "app")
            ev = event("@HermesBot hello", author_id=ADMIN_ID, username="admin",
                       is_bot=False, thread_id=12, message_id=1)
            run(channel.handle_event(ev))
            self.assertEqual(calls, [])
            self.assertFalse((root / "app").exists())
            self.assertFalse((root / ".swarmly-worktrees").exists())
            self.assertFalse((root / "_scratch" / "topic-12").exists())

    def test_a_member_with_no_checkout_clones_under_root_before_worktree_add(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            channel, calls = self._channel(
                root, {"Hermes": {"roles": ["coordinator"]}})
            # A member whose router record has no cwd yet (the checkout is missing).
            project = ProjectSettings(
                key="app", repo="org/app", cwd="", topics=[(None, 12)],
                worktrees=True, members={"Hermes": {"roles": ["coordinator"]}},
            )
            channel.router = ProjectRouter(
                [project], home_chat_id=GROUP, git=fake_git(calls))
            run(channel.resolve_topic_folder(GROUP, 12))
            self.assertTrue(calls, "no git setup ran")
            self.assertEqual(calls[0][1][0], "clone")
            self.assertEqual(calls[0][0].resolve(), root.resolve())
            self.assertEqual(calls[0][1][-1], "app")
            wt_call = next((path, args) for path, args in calls
                           if args and args[0] == "worktree" and args[1] == "add")
            self.assertEqual(wt_call[0].resolve(), (root / "app").resolve())
            self.assertTrue((root / "app" / ".swarmly-worktrees" / "topic-12" / ".git")
                            .exists())
            self.assertFalse((root / ".swarmly-worktrees").exists())

    def test_single_turn_member_with_empty_cwd_uses_its_project_checkout(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = make_config(
                adapter={"type": "echo", "cwd": str(root)},
                projects={"app": {"repo": "org/app", "topics": [12], "worktrees": True,
                                  "members": {"Hermes": {"roles": ["coordinator"]}}}},
            )
            channel = make_channel(cfg)
            calls = []
            channel._sandbox_git = lambda: fake_git(calls)
            project = ProjectSettings(
                key="app", repo="org/app", cwd="", topics=[(None, 12)],
                worktrees=True, members={"Hermes": {"roles": ["coordinator"]}},
            )
            channel.router = ProjectRouter(
                [project], home_chat_id=GROUP, git=fake_git(calls))
            run(channel.resolve_topic_folder(GROUP, 12))
            self.assertTrue(calls, "resolve_topic_folder did not clone the missing checkout")
            self.assertEqual(calls[0][1][0], "clone")
            self.assertEqual(calls[0][0].resolve(), root.resolve())
            folder = Path(channel._workdir_for(GROUP, 12))
            self.assertEqual(folder.resolve(),
                             (root / "app" / ".swarmly-worktrees" / "topic-12").resolve())
            self.assertFalse((root / "_scratch" / "topic-12").exists())
            self.assertFalse((root / ".swarmly-worktrees" / "topic-12").exists())

    def test_dot_project_keys_never_derive_a_checkout_or_run_git(self):
        from swarmly.telegram.channel import _PROJECT_KEY_RE
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base / "swarm"
            root.mkdir()
            for key in (".", "..", ".hidden"):
                with self.subTest(key=key):
                    self.assertFalse(_PROJECT_KEY_RE.fullmatch(key))
                    channel, calls = self._channel(
                        root, {"Hermes": {"roles": ["coordinator"]}})
                    project = ProjectSettings(
                        key=key, repo="org/app", cwd="", topics=[(None, 12)],
                        worktrees=True, members={"Hermes": {"roles": ["coordinator"]}},
                    )
                    channel.router = ProjectRouter(
                        [project], home_chat_id=GROUP, git=fake_git(calls))
                    self.assertIsNone(channel._project_checkout_path(project))
                    run(channel.resolve_topic_folder(GROUP, 12))
                    self.assertEqual(calls, [])
                    self.assertFalse((base / ".swarmly-worktrees").exists())
                    self.assertFalse((root / ".swarmly-worktrees").exists())
                    self.assertFalse((root / ".hidden").exists())
                    self.assertFalse((root / "_scratch").exists())
            self.assertTrue(_PROJECT_KEY_RE.fullmatch("app.v2"))

    def test_effective_projects_drops_dot_and_invalid_store_project_keys(self):
        from swarmly.state import keys as K
        from tests.test_state_store import Clock as StoreClock, FakeGroup
        from tests.test_swarm_projects import _make_store_channel
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as ws:
            clock = StoreClock()
            channel = _make_store_channel(
                tmp_dir=Path(tmp), alias="Hermes", bot_name="HermesBot",
                role="developer", group=FakeGroup(clock),
                workspace={"root": ws}, fake_add_clone=False)
            channel.is_coordinator = lambda **_kw: True
            run(channel.state_link.store.start())
            run(channel.state_link.store.claim_lease(10 ** 6))
            store = channel.state_link.store
            record = {"repo": "org/app", "folder": "app", "topics": [12],
                      "worktrees": True,
                      "members": {"Hermes": {"roles": ["coordinator"]}}}
            for key in ("..", ".", ".hidden", "app"):
                run(store.write(K.project(key), record))
            from swarmly.telegram.projects import merge_projects, read_store_projects
            projects = channel.effective_projects()
            self.assertIn("app", projects)
            for bad in ("..", ".", ".hidden"):
                self.assertNotIn(bad, projects)
            self.assertEqual(set(read_store_projects(store)), {"app"})
            merged = merge_projects(channel.config, {
                "..": record, ".": record, ".hidden": record, "app": record})
            self.assertEqual(set(merged), {"app"})

    def test_project_checkout_path_rejects_a_cwd_outside_the_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base / "swarm"
            root.mkdir()
            outside = base / "outside"
            outside.mkdir()
            channel, calls = self._channel(
                root, {"Hermes": {"roles": ["coordinator"]}})
            for key, cwd in (("app", outside), ("..", root), (".", root),
                             (".hidden", root)):
                with self.subTest(key=key, cwd=cwd):
                    project = ProjectSettings(
                        key=key, repo="org/app", cwd=str(cwd), topics=[(None, 12)],
                        worktrees=True,
                        members={"Hermes": {"roles": ["coordinator"]}},
                    )
                    channel.router = ProjectRouter(
                        [project], home_chat_id=GROUP, git=fake_git(calls))
                    self.assertIsNone(channel._project_checkout_path(project))
                    before = list(calls)
                    run(channel.resolve_topic_folder(GROUP, 12))
                    self.assertEqual(calls, before)

    def test_adapter_cwd_that_is_the_project_repo_is_reused_when_cwd_is_unset(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base / "swarm"
            (root / ".git").mkdir(parents=True)
            (root / ".git" / "config").write_text(
                '[remote "origin"]\n\turl = https://github.com/org/app.git\n',
                encoding="utf-8")
            channel, calls = self._channel(
                root, {"Hermes": {"roles": ["coordinator"]}})
            project = ProjectSettings(
                key="app", repo="org/app", cwd="", topics=[(None, 12)],
                worktrees=True, members={"Hermes": {"roles": ["coordinator"]}},
            )
            channel.router = ProjectRouter(
                [project], home_chat_id=GROUP, git=fake_git(calls))
            self.assertEqual(channel._project_checkout_path(project), root.resolve())
            run(channel.resolve_topic_folder(GROUP, 12))
            wt_call = next((path, args) for path, args in calls
                           if args and args[0] == "worktree" and args[1] == "add")
            self.assertEqual(wt_call[0].resolve(), root.resolve())
            self.assertFalse((base / ".swarmly-worktrees").exists())

    def test_a_derived_checkout_must_be_a_direct_child_of_the_root(self):
        from unittest import mock
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base / "swarm"
            root.mkdir()
            channel, _calls = self._channel(
                root, {"Hermes": {"roles": ["coordinator"]}})
            project = ProjectSettings(
                key="app", repo="org/app", cwd="", topics=[(None, 12)],
                worktrees=True, members={"Hermes": {"roles": ["coordinator"]}},
            )
            with mock.patch("swarmly.telegram.channel.created_project_cwd",
                            return_value=str(base / "escape")):
                self.assertIsNone(channel._project_checkout_path(project))
            with mock.patch("swarmly.telegram.channel.created_project_cwd",
                            return_value=str(root)):
                self.assertIsNone(channel._project_checkout_path(project))
            with mock.patch("swarmly.telegram.channel.created_project_cwd",
                            return_value=str(root / "app")):
                self.assertEqual(channel._project_checkout_path(project),
                                 (root / "app").resolve())

    def test_a_member_with_a_derived_missing_checkout_clones_then_worktree(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            channel, calls = self._channel(
                root, {"Hermes": {"roles": ["coordinator"]}})
            run(channel.resolve_topic_folder(GROUP, 12))
            self.assertEqual(calls[0][1][0], "clone")
            self.assertEqual(calls[0][0].resolve(), root.resolve())
            wt_call = next((path, args) for path, args in calls
                           if args and args[0] == "worktree" and args[1] == "add")
            self.assertEqual(wt_call[0].resolve(), (root / "app").resolve())
            self.assertTrue((root / "app" / ".swarmly-worktrees" / "topic-12" / ".git")
                            .exists())


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
