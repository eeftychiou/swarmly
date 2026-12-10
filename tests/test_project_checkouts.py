"""Per-bot checkouts on assignment (dashboard v2 §5.3, #609).

A bot clones a project's checkout on the first beat after it is **assigned**, never at add
time; an unassigned bot never clones and keeps whatever checkout already exists. The
adapter's own folder is reused when it already is the project's repo, a config override
wins, and the no-``workspace.root`` fallback never lands inside a git work tree.
"""

from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from swarmly.state import keys as K
from tests.aio import run
from tests.test_state_store import Clock as StoreClock, FakeGroup
from tests.test_swarm_projects import _make_store_channel
from tests.test_telegram_channel import ADMIN_ID, GROUP, event, make_config


def _git_checkout(path: Path, origin: str = "https://github.com/org/repo.git") -> None:
    (path / ".git").mkdir(parents=True, exist_ok=True)
    (path / ".git" / "config").write_text(
        '[core]\n\tbare = false\n[remote "origin"]\n\turl = ' + origin + "\n",
        encoding="utf-8")


def _linked_worktree(path: Path, main: Path, name: str, origin: str) -> None:
    """Make *path* a linked work tree of the checkout at *main* (a ``.git`` file)."""
    gitdir = main / ".git" / "worktrees" / name
    gitdir.mkdir(parents=True, exist_ok=True)
    (gitdir / "commondir").write_text("../..\n", encoding="utf-8")
    path.mkdir(parents=True, exist_ok=True)
    (path / ".git").write_text(f"gitdir: {gitdir}\n", encoding="utf-8")
    _git_checkout(main, origin)


class TestCheckoutPathPerBot(unittest.TestCase):
    def test_unassigned_bot_gets_no_derived_checkout(self):
        from swarmly.telegram.projects import merge_projects
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "swarm"
            cfg = make_config(
                agent={"alias": "Hermes"},
                workspace={"root": str(root)},
                state={"backend": "telegram"},
            )
            record = {"repo": "org/app", "topics": [12], "state": "active",
                      "members": {"Codex": {"roles": ["developer"]}}}
            merged = merge_projects(cfg, {"app": record})
            self.assertTrue(merged["app"].enabled)
            # Not assigned: no `<root>/<key>-<alias>` checkout of its own to clone.
            self.assertEqual(merged["app"].cwd, "")

            assigned = dict(record, members={"Hermes": {"roles": ["developer"]}})
            merged = merge_projects(cfg, {"app": assigned})
            self.assertEqual(Path(merged["app"].cwd), root / "app-hermes")

    def test_members_less_project_keeps_the_legacy_checkout(self):
        from swarmly.telegram.projects import merge_projects
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "swarm"
            cfg = make_config(
                agent={"alias": "Hermes"},
                workspace={"root": str(root)},
                state={"backend": "telegram"},
            )
            merged = merge_projects(
                cfg, {"app": {"repo": "org/app", "topics": [12], "state": "active"}})
            self.assertEqual(Path(merged["app"].cwd), root / "app-hermes")

    def test_a_local_cwd_override_still_wins(self):
        from swarmly.telegram.projects import merge_projects
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "swarm"
            override = Path(tmp) / "somewhere" / "app"
            cfg = make_config(
                agent={"alias": "Hermes"},
                workspace={"root": str(root)},
                state={"backend": "telegram"},
                projects={"app": {"repo": "org/app", "cwd": str(override),
                                  "topics": [12]}},
            )
            record = {"repo": "org/app", "topics": [12], "state": "active",
                      "members": {"Codex": {"roles": ["developer"]}}}
            merged = merge_projects(cfg, {"app": record})
            # §5.3: `projects.<key>.cwd` stays a local override, assignment or not.
            self.assertEqual(merged["app"].cwd, str(override))


class TestWorkTreeFallback(unittest.TestCase):
    def test_fallback_never_resolves_inside_a_work_tree(self):
        from swarmly.telegram.config import project_cwd_for
        with tempfile.TemporaryDirectory() as tmp:
            main = Path(tmp) / "repo"
            _git_checkout(main)
            linked = main / ".swarmly-worktrees" / "topic-1"
            _linked_worktree(linked, main, "topic-1", "https://github.com/org/repo.git")

            # adapter.cwd is a linked work tree: its parent is inside the repo's tree.
            cfg = make_config(adapter={"type": "echo", "cwd": str(linked)})
            self.assertEqual(project_cwd_for(cfg, "app", "org/other"), "")

            # adapter.cwd is a sub-folder of a checkout: same rule.
            sub = main / "pkg"
            sub.mkdir()
            cfg = make_config(adapter={"type": "echo", "cwd": str(sub)})
            self.assertEqual(project_cwd_for(cfg, "app", "org/other"), "")

            # A plain folder is still a workspace root...
            plain = Path(tmp) / "workspace"
            plain.mkdir()
            cfg = make_config(adapter={"type": "echo", "cwd": str(plain)})
            self.assertEqual(Path(project_cwd_for(cfg, "app", "org/other")).parent,
                             Path(tmp))

            # ...and adapter.cwd itself is reused when it is the project's repo.
            cfg = make_config(adapter={"type": "echo", "cwd": str(main)})
            self.assertEqual(project_cwd_for(cfg, "app", "org/repo"), str(main))

    def test_workspace_root_wins_over_the_fallback(self):
        from swarmly.telegram.config import project_cwd_for
        with tempfile.TemporaryDirectory() as tmp:
            main = Path(tmp) / "repo"
            _git_checkout(main)
            root = Path(tmp) / "swarm"
            cfg = make_config(adapter={"type": "echo", "cwd": str(main)},
                              workspace={"root": str(root)})
            self.assertEqual(Path(project_cwd_for(cfg, "app", "org/other")),
                             root / "app-hermes")


class TestNoCloneWithoutAssignment(unittest.TestCase):
    def _channel(self, tmp: Path, group: FakeGroup):       # noqa: ANN001 - test helper
        return _make_store_channel(
            tmp_dir=tmp, alias="Hermes", bot_name="HermesBot", role="developer",
            group=group, workspace={"root": str(tmp / "swarm")},
        )

    def test_unassigned_bot_never_clones_and_keeps_the_checkout(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp = Path(tmp_dir)
            checkout = (tmp / "swarm" / "myapp-hermes").resolve()
            group = FakeGroup(StoreClock())
            ch = self._channel(tmp, group)

            calls = []
            real_run = subprocess.run

            def fake_run(cmd, **kwargs):
                if "clone" in cmd:
                    calls.append(list(cmd))
                    target = Path(cmd[-1])
                    target.mkdir(parents=True, exist_ok=True)
                    (target / ".git").mkdir(exist_ok=True)
                    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
                return real_run(cmd, **kwargs)

            async def go():
                await ch.state_link.store.start()
                res = await ch.state_link.store.write(
                    K.project("myapp"),
                    {"repo": "org/myapp", "topics": [77], "state": "active",
                     "members": {"Codex": {"roles": ["coordinator"]}}},
                )
                self.assertTrue(res.applied)
                await ch.state_link.store.refresh()
                ch._rebuild_router()
                ch.topics.remember(GROUP, 77, "MyApp")

                with mock.patch("swarmly.telegram.projects.subprocess.run",
                                side_effect=fake_run):
                    await ch.handle_event(event(
                        "@HermesBot build feature", author_id=ADMIN_ID,
                        username="admin", is_bot=False, thread_id=77, message_id=13,
                    ))
                    self.assertEqual(calls, [])
                    self.assertFalse(checkout.exists())

                    # A checkout that already exists is left where it is.
                    _git_checkout(checkout, "https://github.com/org/myapp.git")
                    await ch.handle_event(event(
                        "@HermesBot follow up", author_id=ADMIN_ID,
                        username="admin", is_bot=False, thread_id=77, message_id=14,
                    ))
                    self.assertEqual(calls, [])
                    self.assertTrue((checkout / ".git").is_dir())

            run(go())

    def test_assigned_bot_clones_once(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp = Path(tmp_dir)
            checkout = (tmp / "swarm" / "myapp-hermes").resolve()
            group = FakeGroup(StoreClock())
            ch = self._channel(tmp, group)

            calls = []
            real_run = subprocess.run

            def fake_run(cmd, **kwargs):
                if "clone" in cmd:
                    calls.append(list(cmd))
                    target = Path(cmd[-1])
                    target.mkdir(parents=True, exist_ok=True)
                    (target / ".git").mkdir(exist_ok=True)
                    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
                return real_run(cmd, **kwargs)

            async def go():
                await ch.state_link.store.start()
                res = await ch.state_link.store.write(
                    K.project("myapp"),
                    {"repo": "org/myapp", "topics": [77], "state": "active",
                     "members": {"Hermes": {"roles": ["developer"]}}},
                )
                self.assertTrue(res.applied)
                await ch.state_link.store.refresh()
                ch._rebuild_router()
                ch.topics.remember(GROUP, 77, "MyApp")

                with mock.patch("swarmly.telegram.projects.subprocess.run",
                                side_effect=fake_run):
                    await ch.handle_event(event(
                        "@HermesBot build feature", author_id=ADMIN_ID,
                        username="admin", is_bot=False, thread_id=77, message_id=13,
                    ))
                    self.assertEqual(len(calls), 1)
                    self.assertEqual(Path(calls[0][-1]).resolve(), checkout)
                    await ch.handle_event(event(
                        "@HermesBot follow up", author_id=ADMIN_ID,
                        username="admin", is_bot=False, thread_id=77, message_id=14,
                    ))
                    self.assertEqual(len(calls), 1)

            run(go())


if __name__ == "__main__":       # pragma: no cover
    unittest.main()
