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
            self.assertEqual(Path(merged["app"].cwd), root / "app")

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
            self.assertEqual(Path(merged["app"].cwd), root / "app")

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


class TestProjectFolderUnderCwd(unittest.TestCase):
    def test_the_folder_is_cwd_slash_name(self):
        # Admin, 17 Dec: a project lives at CWD/<name>, whatever the cwd is; the cwd being a
        # plain folder is the bot's setting, not something the code works around.
        from swarmly.telegram.config import project_cwd_for
        with tempfile.TemporaryDirectory() as tmp:
            main = Path(tmp) / "repo"
            _git_checkout(main)
            plain = Path(tmp) / "workspace"
            plain.mkdir()
            for cwd in (plain, main, main / "pkg"):
                cfg = make_config(adapter={"type": "echo", "cwd": str(cwd)})
                self.assertEqual(Path(project_cwd_for(cfg, "app", "org/other")), cwd / "app")
            # adapter.cwd itself is reused when it is the project's repo.
            cfg = make_config(adapter={"type": "echo", "cwd": str(main)})
            self.assertEqual(project_cwd_for(cfg, "app", "org/repo"), str(main))

    def test_a_sandboxed_bot_keeps_projects_under_its_cwd(self):
        # The sandbox mounts adapter.cwd, so CWD/<name> is inside the container too.
        from swarmly.telegram.config import project_cwd_for
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_config(adapter={"type": "echo", "cwd": tmp},
                              sandbox={"backend": "docker"})
            self.assertTrue(cfg.sandbox.enabled)
            self.assertEqual(Path(project_cwd_for(cfg, "app", "org/app")), Path(tmp) / "app")

    def test_workspace_root_wins_over_the_cwd(self):
        from swarmly.telegram.config import project_cwd_for
        with tempfile.TemporaryDirectory() as tmp:
            main = Path(tmp) / "repo"
            _git_checkout(main)
            root = Path(tmp) / "swarm"
            cfg = make_config(adapter={"type": "echo", "cwd": str(main)},
                              workspace={"root": str(root)})
            self.assertEqual(Path(project_cwd_for(cfg, "app", "org/other")),
                             root / "app")


class TestNoCloneWithoutAssignment(unittest.TestCase):
    def _channel(self, tmp: Path, group: FakeGroup):       # noqa: ANN001 - test helper
        return _make_store_channel(
            tmp_dir=tmp, alias="Hermes", bot_name="HermesBot", role="developer",
            group=group, workspace={"root": str(tmp / "swarm")},
        )

    def test_unassigned_bot_never_clones_and_keeps_the_checkout(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp = Path(tmp_dir)
            checkout = (tmp / "swarm" / "myapp").resolve()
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
                await ch.state_link.store.claim_lease(10 ** 6)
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
            checkout = (tmp / "swarm" / "myapp").resolve()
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
                await ch.state_link.store.claim_lease(10 ** 6)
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


class TestTheDerivedPathMatrix(unittest.TestCase):
    """W5 (#632): the path contract as a matrix, not one scenario per shape.

    Revised 17 Dec (admin): a derived checkout is ``<workspace.root or adapter.cwd>/<key>``,
    whatever the cwd is (the bot's own repo is reused only when it *is* the project's repo,
    and an admin override is the admin's own decision).
    """

    def _tree(self, root: Path) -> dict:
        repo = root / "repo"
        _git_checkout(repo)
        pkg = repo / "pkg"
        pkg.mkdir()
        other = root / "other"
        _git_checkout(other, "https://github.com/org/other.git")
        other_pkg = other / "pkg"
        other_pkg.mkdir()
        linked = repo / ".swarmly-worktrees" / "topic-1"
        _linked_worktree(linked, repo, "topic-1", "https://github.com/org/repo.git")
        plain = root / "plain"
        plain.mkdir()
        swarm = root / "swarm"
        swarm.mkdir()
        return {"repo": repo, "pkg": pkg, "other": other, "other_pkg": other_pkg,
                "linked": linked, "plain": plain, "swarm": swarm}

    def test_every_shape_derives_cwd_slash_key(self):
        from swarmly.telegram.config import project_cwd_for

        with tempfile.TemporaryDirectory() as tmp:
            t = self._tree(Path(tmp))
            root = t["swarm"]
            cases = [
                # (adapter.cwd, project repo, workspace root, expected, why)
                (t["repo"], "org/repo", root, t["repo"], "adapter.cwd is the project repo"),
                (t["repo"], "org/repo", None, t["repo"], "repo reuse needs no root"),
                (t["repo"], "org/app", root, root / "app", "workspace.root wins"),
                (t["plain"], "org/app", None, t["plain"] / "app", "CWD/<name>"),
                (t["pkg"], "org/app", None, t["pkg"] / "app", "CWD/<name>, whatever the cwd"),
                (t["other"], "org/other", None, t["other"], "its own repo is reused"),
            ]
            for adapter_cwd, repo, workspace, expected, why in cases:
                with self.subTest(shape=adapter_cwd.name, repo=repo, root=bool(workspace),
                                  why=why):
                    cfg = make_config(adapter={"type": "echo", "cwd": str(adapter_cwd)},
                                      agent={"alias": "Hermes"},
                                      workspace={"root": str(workspace)} if workspace else {})
                    self.assertEqual(project_cwd_for(cfg, "app", repo), str(expected), why)

    def test_only_an_assigned_bot_gets_the_derived_checkout(self):
        from swarmly.telegram.projects import merge_projects

        with tempfile.TemporaryDirectory() as tmp:
            t = self._tree(Path(tmp))
            cfg = make_config(agent={"alias": "Hermes"},
                              workspace={"root": str(t["swarm"])},
                              state={"backend": "telegram"})
            base = {"repo": "org/app", "topics": [12], "state": "active"}

            def merged(members=None, *, cwd=None):
                cfg_ = cfg
                if cwd is not None:
                    cfg_ = make_config(agent={"alias": "Hermes"},
                                       workspace={"root": str(t["swarm"])},
                                       state={"backend": "telegram"},
                                       adapter={"type": "echo", "cwd": str(cwd)})
                record = dict(base)
                if members is not None:
                    record["members"] = members
                return merge_projects(cfg_, {"app": record})["app"].cwd

            self.assertEqual(merged({"Hermes": {"roles": ["developer"]}}),
                             str(t["swarm"] / "app"))
            self.assertEqual(merged({"Codex": {"roles": ["developer"]}}), "")
            # Members-less is the legacy reading: a checkout, as before 4.4.
            self.assertEqual(merged(), str(t["swarm"] / "app"))
            # A local override is the admin's own decision, assigned or not.
            cfg_ = make_config(agent={"alias": "Hermes"},
                               workspace={"root": str(t["swarm"])},
                               state={"backend": "telegram"},
                               projects={"app": {"repo": "org/app",
                                                 "cwd": str(Path(tmp) / "chosen"),
                                                 "topics": [12]}})
            record = dict(base, members={"Codex": {"roles": ["developer"]}})
            self.assertEqual(merge_projects(cfg_, {"app": record})["app"].cwd,
                             str(Path(tmp) / "chosen"))

