"""Creating a project with ``/project new`` creates its folder and clones the repo (#744).

Acceptance: adding a project automatically creates a folder named after the project key
under the bot's workspace and clones the repo there. The record stores the folder's *name*
only, never a path: every bot resolves ``<its own root>/<name>`` on its own host (admin, 17
Dec), so no two bots share one checkout and no bot gets another host's path. A bot with no
``workspace.root`` keeps it at ``adapter.cwd/<name>`` (admin: CWD/PROJECTNAME);
explicit ``projects.<key>.cwd`` bindings keep winning.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from swarmly.state import keys as K
from tests.aio import run
from tests.test_state_store import Clock as StoreClock, FakeGroup
from tests.test_swarm_projects import _make_store_channel
from tests.test_telegram_channel import ADMIN_ID, GROUP, event, make_config


def _fake_git(calls):
    def git(path, *args, **kwargs):
        calls.append((path, args, kwargs))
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


class TestAddCreatesProjectFolder(unittest.TestCase):
    def test_add_creates_the_key_folder_and_clones_the_repo(self):
        with tempfile.TemporaryDirectory() as d1, tempfile.TemporaryDirectory() as ws:
            clock = StoreClock()
            channel = _make_store_channel(
                tmp_dir=Path(d1), alias="Hermes", bot_name="HermesBot",
                role="developer", group=FakeGroup(clock),
                workspace={"root": ws}, fake_add_clone=False,
            )
            channel.is_coordinator = lambda **_kw: True
            calls = []
            channel._sandbox_git = lambda: _fake_git(calls)

            async def go():
                await channel.state_link.store.start()
                await channel.state_link.store.claim_lease(10 ** 6)
                await channel.handle_event(event(
                    "/project new presshub eeftychiou/presshub",
                    author_id=ADMIN_ID, username="admin", is_bot=False,
                    thread_id=50, message_id=1,
                ))

            run(go())
            folder = Path(ws) / "presshub"
            self.assertTrue((folder / ".git").is_dir(), "project folder was not cloned")
            self.assertEqual(len(calls), 1)
            path, args, _kwargs = calls[0]
            self.assertEqual(Path(path).resolve(), Path(ws).resolve())
            self.assertEqual(args, ("clone", "https://github.com/eeftychiou/presshub",
                                    "presshub"))
            record = channel.state_link.store.read(K.project("presshub"))
            self.assertEqual(record.get("folder"), "presshub")
            self.assertNotIn("cwd", record, "the record must not carry a host path")
            reply = channel._test_sender.sent[-1]["text"]
            self.assertIn("Project 'presshub' created", reply)
            self.assertIn(str(folder), reply)

    def test_each_bot_resolves_the_folder_under_its_own_root(self):
        with tempfile.TemporaryDirectory() as d1, tempfile.TemporaryDirectory() as d2, \
                tempfile.TemporaryDirectory() as ws1, tempfile.TemporaryDirectory() as ws2:
            clock = StoreClock()
            group = FakeGroup(clock)
            claude = _make_store_channel(
                tmp_dir=Path(d1), alias="Claude", bot_name="ClaudeBot",
                role="coordinator", group=group, workspace={"root": ws1},
                fake_add_clone=False,
            )
            codex = _make_store_channel(
                tmp_dir=Path(d2), alias="Codex", bot_name="CodexBot",
                role="developer", group=group, workspace={"root": ws2},
            )
            claude.is_coordinator = lambda **_kw: True
            codex.is_coordinator = lambda **_kw: False
            calls = []
            claude._sandbox_git = lambda: _fake_git(calls)

            async def go():
                await claude.state_link.store.start()
                await claude.state_link.store.claim_lease(10 ** 6)
                await codex.state_link.store.start()
                await claude.handle_event(event(
                    "/project new app org/app",
                    author_id=ADMIN_ID, username="admin", is_bot=False,
                    thread_id=50, message_id=1,
                ))
                await claude.handle_event(event(
                    "/project bind app",
                    author_id=ADMIN_ID, username="admin", is_bot=False,
                    thread_id=50, message_id=2,
                ))
                await codex.state_link.beat()
                project = codex.router.project_for(GROUP, 50)
                self.assertIsNotNone(project)
                self.assertEqual(Path(project.cwd).resolve(),
                                 (Path(ws2) / "app").resolve(),
                                 "another bot must use its own root, not the adder's")

            run(go())
            self.assertTrue((Path(ws1) / "app" / ".git").is_dir())

    def test_without_workspace_root_the_folder_is_under_adapter_cwd(self):
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as d1:
            home = Path(tmp) / "swarmly"
            (home / ".git").mkdir(parents=True)
            (home / ".git" / "config").write_text(
                '[core]\n\tbare = false\n[remote "origin"]\n\turl = '
                'https://github.com/eeftychiou/swarmly.git\n', encoding="utf-8")
            clock = StoreClock()
            channel = _make_store_channel(
                tmp_dir=Path(d1), alias="Hermes", bot_name="HermesBot",
                role="developer", group=FakeGroup(clock), fake_add_clone=False,
            )
            channel.is_coordinator = lambda **_kw: True
            channel.config.adapter.cwd = str(home)
            calls = []
            channel._sandbox_git = lambda: _fake_git(calls)

            async def go():
                await channel.state_link.store.start()
                await channel.state_link.store.claim_lease(10 ** 6)
                await channel.handle_event(event(
                    "/project new presshub owner/presshub",
                    author_id=ADMIN_ID, username="admin", is_bot=False,
                    thread_id=50, message_id=1,
                ))

            run(go())
            record = channel.state_link.store.read(K.project("presshub"))
            self.assertEqual(record.get("folder"), "presshub")
            self.assertTrue((home / "presshub" / ".git").is_dir())


class TestCloneFailureFallback(unittest.TestCase):
    def test_clone_failure_keeps_the_record_and_retries_on_first_use(self):
        with tempfile.TemporaryDirectory() as d1, tempfile.TemporaryDirectory() as ws:
            clock = StoreClock()
            group = FakeGroup(clock)
            channel = _make_store_channel(
                tmp_dir=Path(d1), alias="Hermes", bot_name="HermesBot",
                role="developer", group=group, workspace={"root": ws},
                fake_add_clone=False,
            )
            channel.is_coordinator = lambda **_kw: True
            folder = Path(ws) / "app"
            state = {"ok": False}
            calls = []

            def git(path, *args, **kwargs):
                if args and args[0] == "clone":
                    calls.append((path, args))
                    if state["ok"]:
                        target = Path(path) / args[-1]
                        target.mkdir(parents=True, exist_ok=True)
                        (target / ".git" / "info").mkdir(parents=True, exist_ok=True)
                        return 0, ""
                    return 1, "fatal: unable to access repository"
                if args and args[0] == "worktree" and len(args) >= 3 and args[1] == "add":
                    target = Path(path) / args[2]
                    target.mkdir(parents=True, exist_ok=True)
                    (target / ".git").write_text("gitdir: fake\n", encoding="utf-8")
                    return 0, ""
                return 0, ""

            channel._sandbox_git = lambda: git
            # One online member would auto-pause a real project (#6.2); this test is about
            # the clone retry.
            channel.project_auto_pause_reason = lambda key, **_kw: ""

            async def go():
                await channel.state_link.store.start()
                await channel.state_link.store.claim_lease(10 ** 6)
                await channel.handle_event(event(
                    "/project new app org/app",
                    author_id=ADMIN_ID, username="admin", is_bot=False,
                    thread_id=50, message_id=1,
                ))
                reply = channel._test_sender.sent[-1]["text"]
                self.assertIn("Project 'app' created", reply)
                self.assertIn("cloning into", reply)
                self.assertIn("retry on first use", reply)
                record = channel.state_link.store.read(K.project("app"))
                self.assertEqual(record.get("folder"), "app")
                self.assertFalse(folder.exists())
                self.assertEqual(len(calls), 1)
                await channel.handle_event(event(
                    "/project assign app Hermes coordinator",
                    author_id=ADMIN_ID, username="admin", is_bot=False,
                    thread_id=50, message_id=20,
                ))
                await channel.handle_event(event(
                    "/project bind app",
                    author_id=ADMIN_ID, username="admin", is_bot=False,
                    thread_id=50, message_id=2,
                ))

                # First real turn retries the clone now that the repo is reachable.
                state["ok"] = True
                channel.topics.remember(GROUP, 50, "App")
                await channel.handle_event(event(
                    "@HermesBot hello",
                    author_id=ADMIN_ID, username="admin", is_bot=False,
                    thread_id=50, message_id=3,
                ))
                # bind also tried to prepare the folder; the first turn's clone succeeded.
                self.assertEqual(len(calls), 3)
                self.assertTrue((folder / ".git").is_dir())
                self.assertIn("@HermesBot hello",
                              channel._test_sender.sent[-1]["text"])

            run(go())


class TestNoWorkspaceRoot(unittest.TestCase):
    def test_new_refuses_clearly_when_no_folder_can_be_derived(self):
        from swarmly.telegram.commands import is_command_reply
        with tempfile.TemporaryDirectory() as d1:
            clock = StoreClock()
            channel = _make_store_channel(
                tmp_dir=Path(d1), alias="Hermes", bot_name="HermesBot",
                role="developer", group=FakeGroup(clock),
            )
            channel.is_coordinator = lambda **_kw: True

            async def go():
                await channel.state_link.store.start()
                await channel.state_link.store.claim_lease(10 ** 6)
                await channel.handle_event(event(
                    "/project new presshub owner/presshub",
                    author_id=ADMIN_ID, username="admin", is_bot=False,
                    thread_id=50, message_id=1,
                ))

            run(go())
            self.assertIsNone(channel.state_link.store.read(K.project("presshub")))
            reply = channel._test_sender.sent[-1]["text"]
            self.assertIn("Cannot create project 'presshub'", reply)
            self.assertIn("workspace.root", reply)
            self.assertTrue(is_command_reply(reply))


class TestExplicitBindingsUnchanged(unittest.TestCase):
    def test_local_projects_cwd_override_still_wins_over_the_record_folder(self):
        from swarmly.telegram.projects import merge_projects
        with tempfile.TemporaryDirectory() as tmp:
            override = Path(tmp) / "chosen"
            cfg = make_config(
                agent={"alias": "Hermes"},
                workspace={"root": str(Path(tmp) / "swarm")},
                state={"backend": "telegram"},
                projects={"app": {"repo": "org/app", "cwd": str(override),
                                  "topics": [12]}},
            )
            record = {"repo": "org/app", "topics": [12], "state": "active",
                      "cwd": str(Path(tmp) / "swarm" / "app"),
                      "members": {"Codex": {"roles": ["developer"]}}}
            merged = merge_projects(cfg, {"app": record})
            self.assertEqual(Path(merged["app"].cwd), override)


class TestLegacyHostPath(unittest.TestCase):
    def test_a_legacy_absolute_cwd_is_not_read(self):
        # #813 slice 8 clean slate: only the new ``folder`` name is read; a #805 ``cwd``
        # record field is ignored (the record would be removed before deploy).
        from swarmly.telegram.config import project_folder_name, stored_project_cwd
        self.assertEqual(project_folder_name(
            {"cwd": "C:\\Users\\eftyc\\swarm\\presshub"}, "presshub"), "presshub")
        self.assertEqual(project_folder_name({"cwd": "/home/hermes/work/app/"}, "x"), "x")
        self.assertEqual(project_folder_name({"folder": "../etc"}, "app"), "app")
        self.assertEqual(project_folder_name({"folder": ".."}, "app"), "app")
        self.assertEqual(project_folder_name({}, "app"), "app")
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_config(adapter={"type": "echo", "cwd": tmp})
            self.assertEqual(Path(stored_project_cwd(cfg, "presshub", "o/presshub")),
                             Path(tmp) / "presshub")

