"""Swarm-managed projects, workspace.root, /project commands, and disabled-project effects
(section 3 of docs/design/stale-owed-governance-projects.md).
"""

from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from swarmly.github.client import Notification
from swarmly.github.watch import GitHubWatcher
from swarmly.state import keys as K
from swarmly.state.log import StateLog
from swarmly.state.telegram_store import TelegramStore
from swarmly.telegram import owed as ow
from swarmly.telegram.commands import is_command_reply
from swarmly.telegram.config import AgentConfig, ConfigError, ProjectSettings
from swarmly.telegram.projects import (
    ProjectRouter,
    ensure_project_checkout,
    merge_projects,
)
from swarmly.telegram.state_link import StateLink
from swarmly.telegram.topics import TopicMap
from tests.aio import run
from tests.test_state_store import Clock as StoreClock, FakeGroup, FakeIO
from tests.test_telegram_channel import (
    ADMIN_ID,
    GROUP,
    event,
    make_channel,
    make_config,
)

MEMBER_ID = 9876543210
NOW = 2_000_000.0


def _make_store_channel(
    *,
    tmp_dir: Path,
    alias: str = "Claude",
    bot_name: str = "ClaudeBot",
    role: str = "coordinator",
    backend: str = "telegram",
    group: FakeGroup | None = None,
    peers: dict | None = None,
    projects: dict | None = None,
    workspace: dict | None = None,
    extra: dict | None = None,
    fake_add_clone: bool = True,
):
    overrides: dict = {
        "agent": {
            "alias": alias,
            "name": bot_name,
            "role": role,
            "allowed_users": [str(MEMBER_ID)],
        },
        "peers": peers if peers is not None else {},
        "state": {"backend": backend, "dir": str(tmp_dir)},
    }
    if projects is not None:
        overrides["projects"] = projects
    if workspace is not None:
        overrides["workspace"] = workspace
    if extra:
        for k, v in extra.items():
            overrides.setdefault(k, {}).update(v)
    cfg = make_config(**overrides)
    if not peers:
        cfg.peers = {}
        cfg.peer_roles = {}
    cfg.source_path = tmp_dir / "config.yaml"
    channel = make_channel(cfg)
    channel.bot = object()
    channel.topics = TopicMap(None, home_chat_id=GROUP)
    if group is not None and backend == "telegram":
        clock = group.clock
        channel.state_link = StateLink(channel, clock=clock)
        channel.state_link.store = TelegramStore(alias, FakeIO(group, alias), clock=clock)
        channel.state_link.store.CONFIRM_SECONDS = 0.0
        group.stores[alias] = channel.state_link.store
        channel.state_link.configure_project_provenance()
    if fake_add_clone:
        # #744: /project new creates and clones the project folder. Tests that do not
        # exercise the clone itself answer it locally instead of running git over the net.
        async def _fake_ensure(project):
            if not project.cwd:
                return False
            target = Path(project.cwd).expanduser()
            target.mkdir(parents=True, exist_ok=True)
            (target / ".git").mkdir(exist_ok=True)
            return True
        channel._ensure_project_folder = _fake_ensure
    return channel


class TestProjectStoreKeyAndConfig(unittest.TestCase):
    def test_project_store_key_owner_is_anyone_and_deletable(self):
        self.assertEqual(K.project("webapp"), "project/webapp")
        self.assertEqual(K.project_of("project/webapp"), "webapp")
        self.assertIsNone(K.project_of("topic/12"))
        self.assertTrue(K.valid("project/my-proj_1.0"))
        self.assertFalse(K.valid("project/bad key"))
        self.assertEqual(K.owner("project/webapp"), K.ANYONE)

        with tempfile.TemporaryDirectory() as d1:
            clock = StoreClock()
            group = FakeGroup(clock)
            claude = _make_store_channel(tmp_dir=Path(d1), alias="Claude", group=group)
            codex = _make_store_channel(
                tmp_dir=Path(d1), alias="Codex", bot_name="CodexBot",
                role="developer", group=group,
            )

            async def go():
                await claude.state_link.store.start()
                await codex.state_link.store.start()
                # The live lease holder may write project/<key>; provenance is enforced (#984).
                await codex.state_link.store.claim_lease(10 ** 6)
                res = await codex.state_link.store.write(
                    K.project("webapp"),
                    {"repo": "org/webapp", "topics": [12], "enabled": True},
                )
                self.assertTrue(res.applied)
                await claude.state_link.store.refresh()
                self.assertEqual(
                    claude.state_link.store.read(K.project("webapp"))["repo"],
                    "org/webapp",
                )
                # Deleting writes None and removes it from keys("project/").
                del_res = await codex.state_link.store.write(K.project("webapp"), None)
                self.assertTrue(del_res.applied)
                self.assertIsNone(codex.state_link.store.read(K.project("webapp")))
                self.assertEqual(codex.state_link.store.keys("project/"), [])

            run(go())

    def test_workspace_root_config_validation_and_backward_compat(self):
        # Backward compatible: no workspace section
        plain = make_config()
        self.assertIsNone(plain.workspace.root)
        self.assertEqual(plain.unknown_keys, [])

        # Missing cwd without workspace.root still fails validation
        no_root = make_config(projects={"app": {"repo": "org/app", "topics": [12]}})
        self.assertTrue(any("projects.app.cwd is required" in p for p in no_root.validate()))

        with tempfile.TemporaryDirectory() as tmp:
            # Missing cwd WITH workspace.root passes validation
            with_root = make_config(
                workspace={"root": tmp},
                projects={"app": {"repo": "org/app", "topics": [12]}},
                sandbox={"backend": "docker"},
            )
            self.assertEqual(with_root.workspace.root, tmp)
            self.assertEqual(with_root.unknown_keys, [])
            retired = "\n".join(with_root.validate())
            self.assertIn("workspace.root is retired", retired)
            self.assertIn("`projects:`", retired)
            # Compare resolved paths: on Windows the temp dir can come back in its 8.3 short
            # form (RUNNER~1) while the sandbox root is the resolved long form.
            self.assertIn(str(Path(tmp).resolve()),
                          [str(Path(root).resolve()) for root in with_root.sandbox.roots])

            # File as workspace.root fails validation
            bad_file = Path(tmp) / "not-a-dir"
            bad_file.write_text("x", encoding="utf-8")
            bad_cfg = make_config(workspace={"root": str(bad_file)})
            self.assertTrue(any("workspace.root is not a directory" in p for p in bad_cfg.validate()))

        # Unknown key under workspace is reported
        with self.assertLogs("swarmly.telegram.config", level="WARNING"):
            typo = make_config(workspace={"roott": "/tmp"})
        self.assertTrue(any("workspace.roott" in u for u in typo.unknown_keys))


class TestProjectMergeAndCloneOnFirstUse(unittest.TestCase):
    def test_merge_rule_overlays_local_overrides_and_disabled_wins(self):
        with tempfile.TemporaryDirectory() as root_dir, tempfile.TemporaryDirectory() as override_dir:
            cfg = make_config(
                agent={"alias": "Codex"},
                workspace={"root": root_dir},
                state={"backend": "telegram"},
                projects={
                    "webapp": {
                        "repo": "org/webapp",
                        "cwd": override_dir,
                        "topics": [12],
                        "worktrees": False,  # explicit local override
                        "enabled": True,
                    },
                    "legacy": {
                        "repo": "org/legacy",
                        "cwd": override_dir,
                        "topics": [99],
                    },
                },
            )
            store_records = {
                "webapp": {
                    "repo": "org/webapp-new",
                    "topics": [12, 15],
                    "enabled": False,  # store disabled wins over config enabled=True
                    "worktrees": True,
                    "reply_chars": 1200,
                },
                "api": {
                    "repo": "org/api",
                    "topics": [44],
                    "enabled": True,
                    "worktrees": True,
                    "reply_chars": 900,
                },
            }
            merged = merge_projects(cfg, store_records)
            self.assertEqual(set(merged.keys()), {"webapp", "legacy", "api"})

            # Store enabled=False wins, store topics/repo/reply_chars apply, local cwd & worktrees win
            self.assertFalse(merged["webapp"].enabled)
            self.assertEqual(merged["webapp"].repo, "org/webapp-new")
            self.assertEqual(merged["webapp"].topics, [(None, 12), (None, 15)])
            self.assertEqual(merged["webapp"].cwd, override_dir)
            self.assertFalse(merged["webapp"].worktrees)
            self.assertEqual(merged["webapp"].reply_chars, 1200)

            # Store-only project gets <root>/<key>-<alias>
            self.assertTrue(merged["api"].enabled)
            self.assertEqual(Path(merged["api"].cwd), Path(root_dir) / "api")
            self.assertTrue(merged["api"].worktrees)

            # Config-only project still works
            self.assertTrue(merged["legacy"].enabled)
            self.assertEqual(merged["legacy"].repo, "org/legacy")

            # When state.backend != telegram, store records are ignored
            cfg_off = make_config(
                agent={"alias": "Codex"},
                workspace={"root": root_dir},
                state={"backend": "off"},
                projects={
                    "webapp": {"repo": "org/webapp", "cwd": override_dir, "topics": [12]},
                },
            )
            merged_off = merge_projects(cfg_off, store_records)
            self.assertEqual(list(merged_off.keys()), ["webapp"])
            self.assertTrue(merged_off["webapp"].enabled)

    def test_clone_at_add_under_guard_and_not_on_status(self):
        with tempfile.TemporaryDirectory() as tmp:
            root_dir = Path(tmp) / "swarm"
            d1 = Path(tmp) / "state"
            d1.mkdir()
            clock = StoreClock()
            group = FakeGroup(clock)
            ch = _make_store_channel(
                tmp_dir=d1,
                alias="Hermes",
                bot_name="HermesBot",
                role="developer",
                group=group,
                workspace={"root": str(root_dir)},
                fake_add_clone=False,
            )

            expected_cwd = (root_dir / "myapp").resolve()
            calls = []
            real_run = subprocess.run

            def fake_run(cmd, **kwargs):
                if "clone" in cmd:
                    calls.append((list(cmd), dict(kwargs.get("env") or {})))
                    target_path = Path(cmd[-1])
                    target_path.mkdir(parents=True, exist_ok=True)
                    (target_path / ".git").mkdir(exist_ok=True)
                    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
                return real_run(cmd, **kwargs)

            async def go():
                await ch.state_link.store.start()
                await ch.state_link.store.claim_lease(10 ** 6)
                with mock.patch("swarmly.telegram.projects.subprocess.run", side_effect=fake_run):
                    # #744: /project new itself creates and clones the project folder.
                    await ch.handle_event(event(
                        "/project new myapp org/myapp",
                        author_id=ADMIN_ID, username="admin", is_bot=False,
                        thread_id=77, message_id=10,
                    ))
                    await ch.handle_event(event(
                        "/project bind myapp",
                        author_id=ADMIN_ID, username="admin", is_bot=False,
                        thread_id=77, message_id=15,
                    ))
                    self.assertEqual(len(calls), 1)
                    cmd, env = calls[0]
                    self.assertIn("git", " ".join(cmd))
                    self.assertIn("clone", cmd)
                    self.assertIn("https://github.com/org/myapp", cmd)
                    self.assertEqual(Path(cmd[-1]).resolve(), expected_cwd)
                    self.assertEqual(env.get("GIT_TERMINAL_PROMPT"), "0")
                    if env.get("SWARMLY_REAL_GIT"):
                        self.assertTrue(any("guard.py" in part for part in cmd))
                    self.assertTrue((expected_cwd / ".git").is_dir())

                    # /status, /project list and later turns must NOT clone again
                    await ch.handle_event(event(
                        "/status@HermesBot",
                        author_id=ADMIN_ID, username="admin", is_bot=False,
                        thread_id=77, message_id=11,
                    ))
                    await ch.handle_event(event(
                        "/project list",
                        author_id=ADMIN_ID, username="admin", is_bot=False,
                        thread_id=77, message_id=12,
                    ))
                    ch.topics.remember(GROUP, 77, "MyApp")
                    await ch.handle_event(event(
                        "@HermesBot build feature",
                        author_id=ADMIN_ID, username="admin", is_bot=False,
                        thread_id=77, message_id=13,
                    ))
                    await ch.handle_event(event(
                        "@HermesBot follow up",
                        author_id=ADMIN_ID, username="admin", is_bot=False,
                        thread_id=77, message_id=14,
                    ))
                    self.assertEqual(len(calls), 1)

            run(go())

    def test_clone_on_first_use_uses_sandbox_git_when_present(self):
        with tempfile.TemporaryDirectory() as tmp:
            proj = ProjectSettings(
                key="app",
                repo="org/app",
                cwd=str(Path(tmp) / "app"),
                topics=[(None, 12)],
            )
            calls = []

            def sandbox_git(path, *args, timeout=15):
                calls.append((path, args, timeout))
                (Path(path) / Path(proj.cwd).name / ".git").mkdir(parents=True, exist_ok=True)
                return 0, ""

            router = ProjectRouter([proj], home_chat_id=GROUP, git=sandbox_git)
            # create=False does not clone
            no_clone = router.workdir_for(proj, 12, create=False)
            self.assertEqual(calls, [])
            self.assertEqual(no_clone, Path(proj.cwd).resolve())

            # create=True clones via sandbox_git
            cloned = router.workdir_for(proj, 12, create=True)
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0][1][:2], ("clone", "https://github.com/org/app"))
            self.assertEqual(cloned, Path(proj.cwd).resolve())


class TestProjectCommandsAndPropagation(unittest.TestCase):
    def test_project_commands_lifecycle_and_peer_heartbeat_sync(self):
        with tempfile.TemporaryDirectory() as d1, tempfile.TemporaryDirectory() as d2, \
                tempfile.TemporaryDirectory() as ws1, tempfile.TemporaryDirectory() as ws2:
            clock = StoreClock()
            group = FakeGroup(clock)
            claude = _make_store_channel(
                tmp_dir=Path(d1), alias="Claude", bot_name="ClaudeBot",
                role="coordinator", group=group, peers={"Codex": "CodexBot"},
                workspace={"root": ws1},
            )
            codex = _make_store_channel(
                tmp_dir=Path(d2), alias="Codex", bot_name="CodexBot",
                role="developer", group=group, peers={"Claude": "ClaudeBot"},
                workspace={"root": ws2},
            )
            claude.is_coordinator = lambda **_kw: True
            codex.is_coordinator = lambda **_kw: False

            async def go():
                await claude.state_link.store.start()
                await claude.state_link.store.claim_lease(10 ** 6)
                await codex.state_link.store.start()

                # Non-admin refused
                await claude.handle_event(event(
                    "/project new app org/app",
                    author_id=MEMBER_ID, username="member", is_bot=False,
                    thread_id=50, message_id=1,
                ))
                refusal = claude._test_sender.sent[-1]["text"]
                self.assertIn("only the admin", refusal)
                self.assertTrue(is_command_reply(refusal))

                # Admin creates the project and binds this topic (peer ignores bare command,
                # coordinator writes & replies)
                await claude.handle_event(event(
                    "/project new app org/app",
                    author_id=ADMIN_ID, username="admin", is_bot=False,
                    thread_id=50, message_id=2,
                ))
                await codex.handle_event(event(
                    "/project new app org/app",
                    author_id=ADMIN_ID, username="admin", is_bot=False,
                    thread_id=50, message_id=2,
                ))
                self.assertEqual(codex._test_sender.sent, [])
                added = claude._test_sender.sent[-1]["text"]
                self.assertIn("Project 'app' created", added)
                self.assertTrue(is_command_reply(added))
                await claude.handle_event(event(
                    "/project bind app",
                    author_id=ADMIN_ID, username="admin", is_bot=False,
                    thread_id=50, message_id=3,
                ))
                rec = claude.state_link.store.read(K.project("app"))
                self.assertEqual(rec["repo"], "org/app")
                self.assertEqual(rec["topics"], [50])
                self.assertTrue(rec["enabled"])
                self.assertEqual(rec["updated_by"], "Claude")
                self.assertTrue(rec["updated_at"])

                # Peer picks it up on next heartbeat with no restart, in its own folder
                # of the recorded name under its own root (admin, 17 Dec).
                self.assertIsNone(codex.router.project_for(GROUP, 50))
                await codex.state_link.beat()
                codex_proj = codex.router.project_for(GROUP, 50)
                self.assertIsNotNone(codex_proj)
                self.assertEqual(codex_proj.key, "app")
                self.assertEqual(Path(codex_proj.cwd), Path(ws2) / "app")

                # Targeted /project@CodexBot list shows its own project folder
                await codex.handle_event(event(
                    "/project@CodexBot list",
                    author_id=ADMIN_ID, username="admin", is_bot=False,
                    thread_id=50, message_id=4,
                ))
                listed = codex._test_sender.sent[-1]["text"]
                self.assertIn("app: repo=org/app enabled topics=[50]", listed)
                self.assertIn(str(Path(ws2) / "app"), listed)
                self.assertTrue(is_command_reply(listed))

                # Bind & unbind in another topic by the project's proven writer (#984).
                await claude.handle_event(event(
                    "/project@ClaudeBot bind app",
                    author_id=ADMIN_ID, username="admin", is_bot=False,
                    thread_id=51, message_id=5,
                ))
                self.assertIn("Bound topic 51 to project 'app'", claude._test_sender.sent[-1]["text"])
                await codex.state_link.beat()
                self.assertEqual(codex.router.project_for(GROUP, 51).key, "app")

                await claude.handle_event(event(
                    "/project unbind app",
                    author_id=ADMIN_ID, username="admin", is_bot=False,
                    thread_id=51, message_id=6,
                ))
                self.assertIn("Unbound topic 51 from project 'app'", claude._test_sender.sent[-1]["text"])
                await codex.state_link.beat()
                self.assertIsNone(codex.router.project_for(GROUP, 51))

                # /project disable & enable
                await claude.handle_event(event(
                    "/project disable app",
                    author_id=ADMIN_ID, username="admin", is_bot=False,
                    thread_id=50, message_id=7,
                ))
                self.assertIn("Project 'app' disabled", claude._test_sender.sent[-1]["text"])
                self.assertIsNone(claude.router.project_for(GROUP, 50))
                await codex.state_link.beat()
                self.assertIsNone(codex.router.project_for(GROUP, 50))
                self.assertEqual(codex.router.disabled_project_for(GROUP, 50).key, "app")

                await claude.handle_event(event(
                    "/project enable app",
                    author_id=ADMIN_ID, username="admin", is_bot=False,
                    thread_id=50, message_id=8,
                ))
                self.assertIn("Project 'app' enabled", claude._test_sender.sent[-1]["text"])
                await codex.state_link.beat()
                self.assertEqual(codex.router.project_for(GROUP, 50).key, "app")

                # /project remove deletes the store record and leaves checkout on disk
                checkout = Path(ws1) / "app"
                checkout.mkdir(parents=True, exist_ok=True)
                (checkout / "README.md").write_text("keep me", encoding="utf-8")
                await claude.handle_event(event(
                    "/project remove app",
                    author_id=ADMIN_ID, username="admin", is_bot=False,
                    thread_id=50, message_id=9,
                ))
                removed = claude._test_sender.sent[-1]["text"]
                self.assertIn("Removed project 'app'", removed)
                self.assertTrue(is_command_reply(removed))
                self.assertIsNone(claude.state_link.store.read(K.project("app")))
                self.assertTrue((checkout / "README.md").is_file())
                await codex.state_link.beat()
                self.assertIsNone(codex.router.project_for(GROUP, 50, include_disabled=True))

            run(go())

    def test_project_import_is_one_time_and_copies_config_projects(self):
        with tempfile.TemporaryDirectory() as d1, tempfile.TemporaryDirectory() as repo_dir:
            clock = StoreClock()
            group = FakeGroup(clock)
            claude = _make_store_channel(
                tmp_dir=Path(d1),
                alias="Claude",
                bot_name="ClaudeBot",
                group=group,
                projects={
                    "swarmly": {
                        "repo": "eeftychiou/swarmly",
                        "cwd": repo_dir,
                        "topics": [10, 11],
                        "worktrees": True,
                        "reply_chars": 1500,
                    },
                },
            )

            async def go():
                await claude.state_link.store.start()
                await claude.state_link.store.claim_lease(10 ** 6)
                await claude.handle_event(event(
                    "/project import",
                    author_id=ADMIN_ID, username="admin", is_bot=False,
                    message_id=1,
                ))
                reply1 = claude._test_sender.sent[-1]["text"]
                self.assertIn("Imported 1 project(s)", reply1)
                self.assertTrue(is_command_reply(reply1))
                rec = claude.state_link.store.read(K.project("swarmly"))
                self.assertEqual(rec["repo"], "eeftychiou/swarmly")
                self.assertEqual(rec["topics"], [10, 11])
                self.assertTrue(rec["worktrees"])
                self.assertEqual(rec["reply_chars"], 1500)

                # Disable in store, then run /project import again -> must not overwrite store
                await claude.handle_event(event(
                    "/project disable swarmly",
                    author_id=ADMIN_ID, username="admin", is_bot=False,
                    message_id=2,
                ))
                await claude.handle_event(event(
                    "/project import",
                    author_id=ADMIN_ID, username="admin", is_bot=False,
                    message_id=3,
                ))
                reply2 = claude._test_sender.sent[-1]["text"]
                self.assertIn("already exist in the store", reply2)
                self.assertFalse(claude.state_link.store.read(K.project("swarmly"))["enabled"])

            run(go())


class TestDisabledProjectEffects(unittest.TestCase):
    def test_disabled_topic_not_routed_answers_once_and_re_enable_clears(self):
        with tempfile.TemporaryDirectory() as d1, tempfile.TemporaryDirectory() as ws:
            clock = StoreClock()
            group = FakeGroup(clock)
            ch = _make_store_channel(
                tmp_dir=Path(d1),
                alias="Hermes",
                bot_name="HermesBot",
                group=group,
                workspace={"root": ws},
            )
            ch.topics.remember(GROUP, 77, "Showcase")
            # This test is about /project disable, not role coverage (#6.2): one online
            # member would auto-pause a real project before the turn.
            ch.project_auto_pause_reason = lambda key, **_kw: ""

            async def go():
                await ch.state_link.store.start()
                await ch.state_link.store.claim_lease(10 ** 6)
                await ch.handle_event(event(
                    "/project new showcase org/showcase",
                    author_id=ADMIN_ID, username="admin", is_bot=False,
                    thread_id=77, message_id=1,
                ))
                await ch.handle_event(event(
                    "/project assign showcase Hermes coordinator",
                    author_id=ADMIN_ID, username="admin", is_bot=False,
                    thread_id=77, message_id=20,
                ))
                await ch.handle_event(event(
                    "/project bind showcase",
                    author_id=ADMIN_ID, username="admin", is_bot=False,
                    thread_id=77, message_id=2,
                ))
                await ch.handle_event(event(
                    "/project disable showcase",
                    author_id=ADMIN_ID, username="admin", is_bot=False,
                    thread_id=77, message_id=3,
                ))
                sent_before = len(ch._test_sender.sent)

                # First task message in a paused topic -> answers once "is paused", no turn
                await ch.handle_event(event(
                    "@HermesBot please review #10",
                    author_id=ADMIN_ID, username="admin", is_bot=False,
                    thread_id=77, message_id=4,
                ))
                self.assertEqual(len(ch._test_sender.sent), sent_before + 1)
                self.assertIn("project showcase is paused", ch._test_sender.sent[-1]["text"])

                # Second message while still disabled -> no repeat reply and no turn
                await ch.handle_event(event(
                    "@HermesBot ping again",
                    author_id=ADMIN_ID, username="admin", is_bot=False,
                    thread_id=77, message_id=5,
                ))
                self.assertEqual(len(ch._test_sender.sent), sent_before + 1)

                # /project enable allows turns again
                await ch.handle_event(event(
                    "/project enable showcase",
                    author_id=ADMIN_ID, username="admin", is_bot=False,
                    thread_id=77, message_id=6,
                ))
                # Fake clone directory so EchoAdapter can run without network
                (Path(ws) / "showcase" / ".git").mkdir(parents=True, exist_ok=True)
                await ch.handle_event(event(
                    "@HermesBot now run",
                    author_id=ADMIN_ID, username="admin", is_bot=False,
                    thread_id=77, message_id=7,
                ))
                self.assertIn("received:", ch._test_sender.sent[-1]["text"])

            run(go())

    def test_wait_check_refuses_disabled_project_repo(self):
        with tempfile.TemporaryDirectory() as d1, tempfile.TemporaryDirectory() as ws:
            clock = StoreClock()
            group = FakeGroup(clock)
            ch = _make_store_channel(
                tmp_dir=Path(d1),
                alias="Hermes",
                bot_name="HermesBot",
                group=group,
                workspace={"root": ws},
            )
            store = ow.OwedStore("Hermes", state_dir=Path(d1), clock=lambda: NOW)
            ch.owed_store = lambda: store

            async def go():
                await ch.state_link.store.start()
                await ch.state_link.store.claim_lease(10 ** 6)
                await ch.handle_event(event(
                    "/project new showcase org/showcase",
                    author_id=ADMIN_ID, username="admin", is_bot=False,
                    thread_id=77, message_id=1,
                ))
                await ch.handle_event(event(
                    "/project bind showcase",
                    author_id=ADMIN_ID, username="admin", is_bot=False,
                    thread_id=77, message_id=2,
                ))
                await ch.handle_event(event(
                    "/project disable showcase",
                    author_id=ADMIN_ID, username="admin", is_bot=False,
                    thread_id=77, message_id=3,
                ))

            run(go())

            # Explicit disabled repo refused even when it is the ONLY project
            out_explicit = ch.apply_wait_lines(
                "Checking\nWAIT merge org/showcase#10 head abc1234 from Codex",
                event("x", thread_id=77),
            )
            self.assertIn("WAIT refused", out_explicit)
            self.assertIn("disabled", out_explicit)
            self.assertEqual(store.open_rows(now=NOW), [])

            # Bare #10 inside the disabled project's topic is also refused
            out_bare = ch.apply_wait_lines(
                "Checking\nWAIT merge #10 head abc1234 from Codex",
                event("x", thread_id=77),
            )
            self.assertIn("WAIT refused", out_bare)
            self.assertEqual(store.open_rows(now=NOW), [])

            # Re-enable -> WAIT succeeds
            run(ch.handle_event(event(
                "/project enable showcase",
                author_id=ADMIN_ID, username="admin", is_bot=False,
                thread_id=77, message_id=4,
            )))
            out_ok = ch.apply_wait_lines(
                "Checking\nWAIT merge org/showcase#10 head abc1234 from Codex",
                event("x", thread_id=77),
            )
            self.assertNotIn("WAIT refused", out_ok)
            self.assertEqual(len(store.open_rows(now=NOW)), 1)

    def test_github_poll_skips_disabled_and_polls_store_projects(self):
        with tempfile.TemporaryDirectory() as d1, tempfile.TemporaryDirectory() as ws:
            clock = StoreClock()
            group = FakeGroup(clock)
            ch = _make_store_channel(
                tmp_dir=Path(d1),
                alias="Claude",
                bot_name="ClaudeBot",
                group=group,
                workspace={"root": ws},
                extra={"github": {"login": "bot-gh", "poll_minutes": 5}},
            )
            ch.is_coordinator = lambda **_kw: True
            ch.lease_fence = lambda: True

            async def go():
                await ch.state_link.store.start()
                await ch.state_link.store.claim_lease(10 ** 6)
                # 4.2: a swarm with a GitHub account probes the repo on add; this test's
                # repos are fixtures, so the probe is answered without the network.
                with mock.patch("swarmly.telegram.channel.repo_readable", return_value=None):
                    await ch.handle_event(event(
                        "/project new active org/active",
                        author_id=ADMIN_ID, username="admin", is_bot=False,
                        thread_id=10, message_id=1,
                    ))
                    await ch.handle_event(event(
                        "/project assign active Claude coordinator",
                        author_id=ADMIN_ID, username="admin", is_bot=False,
                        thread_id=10, message_id=6,
                    ))
                    await ch.handle_event(event(
                        "/project new pausedorg org/disabled",
                        author_id=ADMIN_ID, username="admin", is_bot=False,
                        thread_id=11, message_id=2,
                    ))
                await ch.handle_event(event(
                    "/project disable pausedorg",
                    author_id=ADMIN_ID, username="admin", is_bot=False,
                    thread_id=11, message_id=3,
                ))
                await ch.handle_event(event(
                    "/project new oldarch org/oldarch",
                    author_id=ADMIN_ID, username="admin", is_bot=False,
                    thread_id=11, message_id=4,
                ))
                await ch.handle_event(event(
                    "/project archive oldarch",
                    author_id=ADMIN_ID, username="admin", is_bot=False,
                    thread_id=11, message_id=5,
                ))

                client = mock.MagicMock()
                client.open_prs.return_value = []
                client.notifications.return_value = []
                client.open_issues_with_label.return_value = []

                watcher = GitHubWatcher(
                    ch.config, client=client, state_path=Path(d1) / "gh.json", channel=ch,
                )
                outcome = await watcher.poll_once()
                self.assertEqual(outcome.polled_repos, ["org/active"])
                client.notifications.assert_called_once_with(repo="org/active")

            run(go())

    def test_store_disable_closes_owed_rows_on_next_heartbeat_and_never_wakes(self):
        with tempfile.TemporaryDirectory() as d1, tempfile.TemporaryDirectory() as d2, \
                tempfile.TemporaryDirectory() as ws1, tempfile.TemporaryDirectory() as ws2:
            clock = StoreClock()
            group = FakeGroup(clock)
            claude = _make_store_channel(
                tmp_dir=Path(d1), alias="Claude", bot_name="ClaudeBot",
                role="coordinator", group=group, peers={"Codex": "CodexBot"},
                workspace={"root": ws1},
            )
            codex = _make_store_channel(
                tmp_dir=Path(d2), alias="Codex", bot_name="CodexBot",
                role="developer", group=group, peers={"Claude": "ClaudeBot"},
                workspace={"root": ws2},
            )
            claude.is_coordinator = lambda **_kw: True
            codex.is_coordinator = lambda **_kw: False

            owed_dir = Path(d2) / "owed-store"
            owed_store = ow.OwedStore("Codex", state_dir=owed_dir, clock=lambda: NOW)
            codex.owed_store = lambda: owed_store
            turns = []
            codex._run_own_task = lambda text, chat, thread, name: turns.append((text, chat, thread))

            async def go():
                await claude.state_link.store.start()
                await claude.state_link.store.claim_lease(10 ** 6)
                await codex.state_link.store.start()
                await claude.handle_event(event(
                    "/project new showcase org/showcase",
                    author_id=ADMIN_ID, username="admin", is_bot=False,
                    thread_id=88, message_id=1,
                ))
                await claude.handle_event(event(
                    "/project bind showcase",
                    author_id=ADMIN_ID, username="admin", is_bot=False,
                    thread_id=88, message_id=2,
                ))
                await codex.state_link.beat()
                codex.topics.remember(GROUP, 88, "Showcase")
                row = ow.Row(
                    kind="merge", item="#10", head="abc1234", debtor="Codex",
                    owes="a merge of #10", observed="ready",
                    topic=codex.topics.context(GROUP, 88),
                    opened_by="WAIT line in tg-88 repo=org/showcase",
                    created_at=NOW - 60, updated_at=NOW - 60,
                )
                owed_store.save_all([row])

                # Claude disables the project in the store
                await claude.handle_event(event(
                    "/project disable showcase",
                    author_id=ADMIN_ID, username="admin", is_bot=False,
                    thread_id=88, message_id=3,
                ))

                # Codex's next heartbeat refreshes store, rebuilds router, closes row as project disabled, and never wakes
                await codex.state_link.beat()
                codex.owed_wake_tick(now=NOW)
                saved = owed_store.load()
                self.assertEqual(len(saved), 1)
                self.assertFalse(saved[0].is_open)
                self.assertEqual(saved[0].closed_by, "project paused")
                self.assertEqual(turns, [])

            run(go())


if __name__ == "__main__":
    unittest.main()


class TestProjectCwdFromAdapterCwd(unittest.TestCase):
    """With no projects.<key>.cwd and no workspace.root, adapter.cwd decides (admin, 8 Dec)."""

    @staticmethod
    def _checkout(path: Path, origin: str) -> None:
        (path / ".git").mkdir(parents=True)
        (path / ".git" / "config").write_text(
            '[core]\n\tbare = false\n[remote "origin"]\n\turl = ' + origin + "\n",
            encoding="utf-8")

    def test_same_repo_uses_adapter_cwd_other_repo_goes_under_it(self):
        from swarmly.telegram.config import checkout_repo, project_cwd_for
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "pr3-deepseek"
            self._checkout(home, "https://github.com/eeftychiou/swarmly.git")
            self.assertEqual(checkout_repo(str(home)), "eeftychiou/swarmly")
            cfg = make_config(adapter={"type": "echo", "cwd": str(home)})
            self.assertEqual(project_cwd_for(cfg, "swarmly", "eeftychiou/Swarmly"), str(home))
            # Admin, 17 Dec: every project lives at CWD/<name>, whatever the cwd is.
            other = project_cwd_for(cfg, "showcase", "eeftychiou/swarmly-showcase")
            self.assertEqual(Path(other), home / "showcase")
            self.assertTrue(any(
                "`projects:`" in p and "retired" in p for p in
                make_config(adapter={"type": "echo", "cwd": str(home)},
                            projects={"showcase": {"repo": "eeftychiou/swarmly-showcase",
                                                   "topics": [12]}}).validate()))

    def test_ssh_origin_and_no_adapter_cwd(self):
        from swarmly.telegram.config import checkout_repo, project_cwd_for
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "co"
            self._checkout(home, "git@github.com:Owner/Name.git")
            self.assertEqual(checkout_repo(str(home)), "owner/name")
            self.assertEqual(checkout_repo(str(Path(tmp) / "missing")), "")
        self.assertEqual(project_cwd_for(make_config(), "x", "o/x"), "")


class TestProjectFolderWithoutUrl(unittest.TestCase):
    """#937: a project created without a GitHub URL still gets its folder before a turn."""

    def _channel(self, root: Path, *, max_parallel_turns: int = 1):
        group = FakeGroup(StoreClock(NOW))
        ch = _make_store_channel(
            tmp_dir=root,
            alias="Hermes",
            bot_name="HermesBot",
            role="coordinator",
            group=group,
            extra={
                "adapter": {"type": "echo", "cwd": str(root)},
                "limits": {"max_parallel_turns": max_parallel_turns,
                           "min_seconds_between_messages": 0,
                           "min_seconds_between_agent_turns": 0,
                           "selftest_seconds": 0},
            },
            fake_add_clone=False,
        )
        ch.bot = None
        ch.is_coordinator = lambda **_: True
        ch.project_auto_pause_reason = lambda key, **_kw: ""
        return ch

    def test_no_url_project_creates_folder_before_turn_for_single_and_parallel(self):
        for parallel in (1, 2):
            with self.subTest(max_parallel_turns=parallel):
                with tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp).resolve()
                    # Even if adapter.cwd is inside a git repo, no worktree is made from it.
                    (root / ".git").mkdir()
                    channel = self._channel(root, max_parallel_turns=parallel)

                    async def go():
                        await channel.state_link.store.start()
                        await channel.state_link.store.claim_lease(10 ** 6)
                        await channel.handle_event(event(
                            "/project new ace", author_id=ADMIN_ID, username="alice",
                            is_bot=False, message_id=1))
                        await channel.handle_event(event(
                            "/project assign ace Hermes coordinator", author_id=ADMIN_ID,
                            username="alice", is_bot=False, message_id=2))
                        await channel.handle_event(event(
                            "/project bind ace", author_id=ADMIN_ID, username="alice",
                            is_bot=False, thread_id=555, message_id=3))

                        target = root / "ace"
                        # Note: /project new may create the folder or not; either way /where
                        # must not create it if missing, and a turn must have it present.
                        if target.exists():
                            target.rmdir()
                        await channel.handle_event(event(
                            "/where@HermesBot", author_id=ADMIN_ID, username="alice",
                            is_bot=False, thread_id=555, message_id=4))
                        self.assertFalse(target.exists())

                        channel._test_sender.sent.clear()
                        await channel.handle_event(event(
                            "@HermesBot hello", author_id=ADMIN_ID, username="alice",
                            is_bot=False, thread_id=555, message_id=5))
                        self.assertTrue(target.is_dir())
                        self.assertFalse((target / ".swarmly-worktrees").exists())
                        reply = channel._test_sender.last
                        self.assertIn("[Hermes] received:", reply)

                    run(go())

    def test_uncreatable_folder_refuses_turn_plainly_without_calling_adapter(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            channel = self._channel(root, max_parallel_turns=1)

            async def go():
                await channel.state_link.store.start()
                await channel.state_link.store.claim_lease(10 ** 6)
                await channel.handle_event(event(
                    "/project new ace", author_id=ADMIN_ID, username="alice",
                    is_bot=False, message_id=1))
                await channel.handle_event(event(
                    "/project assign ace Hermes coordinator", author_id=ADMIN_ID,
                    username="alice", is_bot=False, message_id=2))
                await channel.handle_event(event(
                    "/project bind ace", author_id=ADMIN_ID, username="alice",
                    is_bot=False, thread_id=555, message_id=3))
                target = root / "ace"
                if target.exists():
                    target.rmdir()
                # Block folder creation by placing a regular file at <adapter.cwd>/ace.
                target.write_text("not a dir", encoding="utf-8")

                called = []
                orig = channel.adapter.respond

                async def tracked(msg):
                    called.append(msg)
                    return await orig(msg)

                channel.adapter.respond = tracked
                channel._test_sender.sent.clear()
                await channel.handle_event(event(
                    "@HermesBot hello", author_id=ADMIN_ID, username="alice",
                    is_bot=False, thread_id=555, message_id=4))
                self.assertEqual(called, [])
                reply = channel._test_sender.last
                self.assertIn("does not exist and could not be created", reply)

            run(go())
