"""Every folder a turn runs in gets a working dev environment (devenv.py).

Live, 8 Dec: Antigravity could not QA #565 in its topic's worktree: a fresh
``.swarmly-worktrees/topic-<id>`` has no ``.venv``, and the sandbox's Python has only the
standard library (``ModuleNotFoundError: yaml``), so not one test could run.
"""

import asyncio
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from swarmly.telegram import devenv as dv
from swarmly.telegram import sandbox as sb
from swarmly.telegram.adapters.base import IncomingMessage
from swarmly.telegram.config import AgentConfig, ConfigError
from tests.test_telegram_channel import make_channel, make_config

PYPROJECT = """[project]
name = "demo"
version = "0.1"

[project.optional-dependencies]
telegram = ["aiogram"]
test = ["pytest"]
"""


def folder(**files):
    root = Path(tempfile.mkdtemp())
    for name, text in files.items():
        path = root / name.replace("__", "/")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return root


class FakeRunner:
    def __init__(self, fail_at=None):
        self.calls = []
        self.fail_at = fail_at

    def __call__(self, where, argv, timeout):
        self.calls.append((where, list(argv)))
        if self.fail_at is not None and self.fail_at in " ".join(argv):
            return 1, "Collecting aiogram\nERROR: No matching distribution found for aiogram"
        if argv[:1] == ["uv"]:
            return 127, "uv: not found"
        return 0, ""


class TestSettings(unittest.TestCase):

    def test_auto_by_default(self):
        self.assertEqual(make_config().devenv.setup, "auto")
        self.assertTrue(make_config().devenv.enabled)

    def test_off_and_a_command(self):
        self.assertFalse(make_config(devenv={"setup": "off"}).devenv.enabled)
        self.assertFalse(make_config(devenv={"setup": False}).devenv.enabled)
        config = make_config(devenv={"setup": "make dev", "timeout": 60})
        self.assertEqual((config.devenv.setup, config.devenv.timeout), ("make dev", 60.0))

    def test_bad_values_name_the_key(self):
        for raw in ({"timeout": "soon"}, {"timeout": 0}, {"setup": 3}):
            with self.assertRaises(ConfigError) as caught:
                make_config(devenv=raw)
            self.assertIn("devenv.", str(caught.exception))

    def test_a_projects_own_setup(self):
        config = AgentConfig.from_dict({
            "agent": {"alias": "Codex", "name": "CodexBot"}, "adapter": {"type": "echo"},
            "projects": {"web": {"repo": "o/web", "cwd": "/tmp/web", "setup": "npm ci"}}})
        self.assertEqual(config.projects["web"].setup, "npm ci")
        self.assertFalse([line for line in config.unknown_keys if "setup" in line])


class TestAutoPlan(unittest.TestCase):

    def test_a_python_project_gets_a_venv_with_every_extra(self):
        root = folder(**{"pyproject.toml": PYPROJECT, "requirements-dev.txt": "ruff\n"})
        plan = dv.auto_plan(root, posix=True, python="python3", has_uv=False)
        self.assertEqual(plan.steps[0], ["python3", "-m", "venv", ".venv"])
        self.assertIn(dv.STARTED, plan.steps[1][-1])
        self.assertIn(".[telegram,test]", plan.steps[2])
        self.assertEqual(plan.steps[3][-2:], ["-r", "requirements-dev.txt"])
        self.assertIn(dv.MARKER, plan.steps[-1][-1])
        self.assertIn(".venv/bin/python -m pytest", plan.ready)

    def test_the_ready_brief_says_affected_tests_not_the_whole_tree(self):
        root = folder(**{"pyproject.toml": PYPROJECT})
        plan = dv.auto_plan(root, posix=True, python="python3", has_uv=False)
        self.assertIn("affected test files", plan.ready)
        self.assertIn("leave the full suite to CI", plan.ready)

    def test_the_ready_brief_keeps_the_full_suite_for_a_reviewer(self):
        root = folder(**{"pyproject.toml": PYPROJECT})
        reviewer = dv.auto_plan(root, posix=True, python="python3", has_uv=False,
                                role="reviewer")
        task = dv.auto_plan(root, posix=True, python="python3", has_uv=False,
                            reviewing=True)
        for plan in (reviewer, task):
            self.assertIn("affected test files locally", plan.ready)
            self.assertIn("when CI cannot run", plan.ready)
            self.assertIn("AGENTS.md §1", plan.ready)
            self.assertNotIn("leave the full suite to CI", plan.ready)

    def test_windows_runs_the_venvs_scripts_python(self):
        plan = dv.auto_plan(folder(**{"setup.py": ""}), posix=False, python="py",
                            has_uv=False)
        self.assertTrue(plan.steps[2][0].endswith("python.exe"))
        self.assertEqual(plan.steps[2][-1], ".")                  # no pyproject: no extras

    def test_uv_lock_with_uv_syncs(self):
        root = folder(**{"pyproject.toml": PYPROJECT, "uv.lock": "lock"})
        plan = dv.auto_plan(root, posix=True, python="python3", has_uv=True)
        self.assertEqual(plan.steps[0][:2], ["uv", "venv"])
        self.assertIn(dv.STARTED, plan.steps[1][-1])
        self.assertEqual(plan.steps[2], ["uv", "sync", "--all-extras", "--frozen", "--quiet"])
        self.assertFalse(any("pip" in step for step in plan.steps))
        self.assertIn(f"uv {dv._lock_digest(root)}", plan.steps[-1][-1])

    def test_a_uv_synced_venv_is_not_synced_again(self):
        root = folder(**{"pyproject.toml": PYPROJECT, "uv.lock": "lock"})
        (root / ".venv").mkdir()
        (root / ".venv" / dv.MARKER).write_text(f"uv {dv._lock_digest(root)}\n")
        for has_uv in (True, False):
            self.assertEqual(dv.auto_plan(root, posix=True, python="python3",
                                          has_uv=has_uv).steps, [])

    def test_a_changed_lock_is_synced_again(self):
        root = folder(**{"pyproject.toml": PYPROJECT, "uv.lock": "lock",
                         ".venv__pyvenv.cfg": "home = /usr", f".venv__{dv.STARTED}": ""})
        (root / ".venv" / dv.MARKER).write_text(f"uv {dv._lock_digest(root)}\n")
        (root / "uv.lock").write_text("a newer lock")
        plan = dv.auto_plan(root, posix=True, python="python3", has_uv=True)
        self.assertIn(["uv", "sync", "--all-extras", "--frozen", "--quiet"], plan.steps)
        self.assertNotIn("venv", plan.steps[0])                    # the venv is reused

    def test_a_pip_venv_is_synced_once_uv_is_there(self):
        """Live, 15 Dec: Codex's .venv was a pip install (the image had no uv) with other
        versions than uv.lock's, marked done, so it was never set up again."""
        for marker in ("ok", None):
            root = folder(**{"pyproject.toml": PYPROJECT, "uv.lock": "lock",
                             ".venv__pyvenv.cfg": "home = /usr", f".venv__{dv.STARTED}": ""})
            (root / ".venv" / dv.MARKER).write_text(
                (marker or f"pip {dv._lock_digest(root)}") + "\n")
            plan = dv.auto_plan(root, posix=True, python="python3", has_uv=True)
            self.assertIn(["uv", "sync", "--all-extras", "--frozen", "--quiet"], plan.steps)

    def test_without_uv_a_pip_install_of_the_lock_stands_and_says_so(self):
        root = folder(**{"pyproject.toml": PYPROJECT, "uv.lock": "lock"})
        plan = dv.auto_plan(root, posix=True, python="python3", has_uv=False)
        self.assertIn(f"pip {dv._lock_digest(root)}", plan.steps[-1][-1])
        (root / ".venv").mkdir()
        (root / ".venv" / dv.MARKER).write_text(f"pip {dv._lock_digest(root)}\n")
        plan = dv.auto_plan(root, posix=True, python="python3", has_uv=False)
        self.assertEqual(plan.steps, [])
        self.assertIn("uv is not installed", plan.ready)

    def test_every_line_says_the_env_is_the_agents_to_repair(self):
        """#747: a bot with a broken .venv repairs it rather than asking the operator."""
        ready = dv.DevenvManager(dv.DevenvSettings(), FakeRunner(), posix=True,
                                 python="python3").ensure(
            str(folder(**{"pyproject.toml": PYPROJECT})))
        failed = dv.DevenvManager(dv.DevenvSettings(), FakeRunner(fail_at="pip"), posix=True,
                                  python="python3").ensure(
            str(folder(**{"pyproject.toml": PYPROJECT})))
        for line in (ready, failed):
            self.assertIn(dv.SELF_REPAIR, line)
            self.assertIn("Do not ask the operator", line)

    def test_the_manager_asks_for_uv_only_when_a_sync_is_due(self):
        root = folder(**{"pyproject.toml": PYPROJECT, "uv.lock": "lock"})
        (root / ".venv").mkdir()
        (root / ".venv" / dv.MARKER).write_text(f"uv {dv._lock_digest(root)}\n")
        runner = FakeRunner()
        manager = dv.DevenvManager(dv.DevenvSettings(), runner, posix=True, python="python3")
        self.assertIn("ready", manager.ensure(str(root)))
        self.assertEqual(runner.calls, [])

    def test_a_finished_setup_is_not_run_again(self):
        root = folder(**{"pyproject.toml": PYPROJECT, f".venv__{dv.MARKER}": "ok"})
        plan = dv.auto_plan(root, posix=True, python="python3", has_uv=False)
        self.assertEqual(plan.steps, [])
        self.assertTrue(plan.ready)                    # the turn is still told where it is

    def test_someone_elses_venv_is_left_alone(self):
        root = folder(**{"pyproject.toml": PYPROJECT, ".venv__pyvenv.cfg": "home = /usr"})
        plan = dv.auto_plan(root, posix=True, python="python3", has_uv=False)
        self.assertEqual(plan.steps, [])
        self.assertIn("its own .venv", plan.ready)

    def test_the_transports_own_venv_is_left_alone(self):
        root = folder(**{"pyproject.toml": PYPROJECT})
        (root / ".venv").symlink_to(sys.prefix, target_is_directory=True)
        self.assertEqual(dv.auto_plan(root, posix=True, python="python3",
                                      has_uv=False).steps, [])

    def test_a_setup_cut_short_is_finished_without_a_new_venv(self):
        root = folder(**{"pyproject.toml": PYPROJECT, ".venv__pyvenv.cfg": "home = /usr",
                         f".venv__{dv.STARTED}": ""})
        plan = dv.auto_plan(root, posix=True, python="python3", has_uv=False)
        self.assertNotIn(["python3", "-m", "venv", ".venv"], plan.steps)
        self.assertTrue(any("pip" in step for step in plan.steps))

    def test_node(self):
        plan = dv.auto_plan(folder(**{"package.json": "{}", "package-lock.json": "{}"}),
                            posix=True, python="python3", has_uv=False)
        self.assertEqual(plan.steps, [["npm", "ci", "--no-audit", "--no-fund"]])
        plan = dv.auto_plan(folder(**{"package.json": "{}", "node_modules__x": ""}),
                            posix=True, python="python3", has_uv=False)
        self.assertEqual(plan.steps, [])

    def test_nothing_to_set_up(self):
        self.assertIsNone(dv.auto_plan(folder(**{"README.md": "hi"}), posix=True,
                                       python="python3", has_uv=False))


class TestManager(unittest.TestCase):

    def manager(self, runner, setup="auto", project_setup=None, clock=None):
        return dv.DevenvManager(dv.DevenvSettings(setup=setup), runner, posix=True,
                                python="python3", project_setup=project_setup,
                                clock=clock or (lambda: 0.0))

    def test_sets_up_once_and_says_where(self):
        runner, root = FakeRunner(), folder(**{"pyproject.toml": PYPROJECT})
        manager = self.manager(runner)
        line = manager.ensure(str(root))
        self.assertIn("Dev environment: ready", line)
        installs = [argv for _, argv in runner.calls if "pip" in argv]
        self.assertEqual(len(installs), 1)
        self.assertEqual(manager.ensure(str(root)), line)
        self.assertEqual([argv for _, argv in runner.calls if "pip" in argv], installs)

    def test_the_ready_brief_changes_with_the_reviewer_task_and_caches_the_env(self):
        runner, root = FakeRunner(), folder(**{"pyproject.toml": PYPROJECT})
        manager = self.manager(runner)
        developer = manager.ensure(str(root))
        reviewer = manager.ensure(str(root), role="reviewer")
        task = manager.ensure(str(root), reviewing=True)
        self.assertIn("affected test files", developer)
        self.assertIn("leave the full suite to CI", developer)
        self.assertIn("affected test files locally", reviewer)
        self.assertIn("when CI cannot run", reviewer)
        self.assertIn("AGENTS.md §1", reviewer)
        self.assertIn("AGENTS.md §1", task)
        self.assertEqual(len([a for _, a in runner.calls if "pip" in a]), 1)

    def test_a_failure_is_said_and_retried_later(self):
        now = {"t": 0.0}
        runner, root = FakeRunner(fail_at="pip"), folder(**{"pyproject.toml": PYPROJECT})
        manager = self.manager(runner, clock=lambda: now["t"])
        line = manager.ensure(str(root))
        self.assertIn("setup failed", line)
        self.assertIn("No matching distribution", line)
        count = len(runner.calls)
        manager.ensure(str(root))
        self.assertEqual(len(runner.calls), count)                  # not on every turn
        now["t"] = dv.RETRY_SECONDS + 1
        manager.ensure(str(root))
        self.assertGreater(len(runner.calls), count)

    def test_a_command_and_a_projects_override(self):
        runner, root = FakeRunner(), folder()
        line = self.manager(runner, setup="make dev").ensure(str(root))
        self.assertEqual(runner.calls[-1][1], ["/bin/sh", "-c", "make dev"])
        self.assertNotIn("make dev", line)          # a command may hold a secret: not shown
        self.assertIn("ready", line)
        runner = FakeRunner()
        self.manager(runner, project_setup=lambda f: "off").ensure(
            str(folder(**{"pyproject.toml": PYPROJECT})))
        self.assertEqual(runner.calls, [])

    def test_one_budget_for_every_step(self):
        now = {"t": 0.0}
        seen = []

        def slow(where, argv, timeout):
            seen.append(timeout)
            now["t"] += 600
            return 0, ""
        manager = dv.DevenvManager(dv.DevenvSettings(timeout=900), slow, posix=True,
                                   python="python3", clock=lambda: now["t"])
        line = manager.ensure(str(folder(**{"pyproject.toml": PYPROJECT})))
        self.assertEqual(seen, [900, 300])
        self.assertIn("budget", line)

    def test_a_folder_the_sandbox_cannot_see_is_skipped(self):
        runner = FakeRunner()
        manager = dv.DevenvManager(dv.DevenvSettings(), runner, posix=True,
                                   python="python3", can_run=lambda f: False)
        self.assertEqual(manager.ensure(str(folder(**{"pyproject.toml": PYPROJECT}))), "")
        self.assertEqual(runner.calls, [])

    def test_off_does_nothing(self):
        runner = FakeRunner()
        self.assertEqual(self.manager(runner, setup="off").ensure(
            str(folder(**{"pyproject.toml": PYPROJECT}))), "")
        self.assertEqual(runner.calls, [])

    def test_a_real_host_run(self):
        root = folder(**{"requirements.txt": "# nothing to install\n"})
        manager = dv.DevenvManager(dv.DevenvSettings(timeout=300), dv.host_runner(),
                                   posix=os.name != "nt", python=sys.executable)
        line = manager.ensure(str(root))
        self.assertIn("ready", line, line)
        self.assertTrue((root / ".venv" / dv.MARKER).is_file())
        self.assertEqual((root / ".venv" / ".gitignore").read_text().strip()[-1:], "*")


class TestNotHeldBySetup(unittest.TestCase):
    """A slow setup goes on in the background; the turn is not held for it."""

    def test_wait_is_parsed(self):
        self.assertEqual(dv.parse_settings(None).wait, dv.DEFAULT_WAIT)
        self.assertEqual(dv.parse_settings({"wait": 0}).wait, 0.0)
        self.assertEqual(dv.parse_settings({"wait": "45"}).wait, 45.0)
        for bad in (-1, True, "soon", float("inf")):
            with self.assertRaises(ValueError):
                dv.parse_settings({"wait": bad})

    def test_a_slow_setup_does_not_hold_the_turn(self):
        gate = threading.Event()
        calls = []

        def slow(where, argv, timeout):
            calls.append(argv)
            if "pip" in argv:
                gate.wait(10)
            return 0, ""
        root = folder(**{"pyproject.toml": PYPROJECT})
        manager = dv.DevenvManager(dv.DevenvSettings(), slow, posix=True, python="python3")
        started = time.monotonic()
        line = manager.ensure_within(str(root), 0.2)
        self.assertLess(time.monotonic() - started, 5)
        self.assertIn("still setting up", line)
        self.assertIn(dv.MARKER, line)
        # A second turn meanwhile joins the same setup, it does not start another one.
        self.assertIn("still setting up", manager.ensure_within(str(root), 0.05))
        setups = [t for t in threading.enumerate()
                  if t.name == f"devenv-{root.resolve().name}" and t.is_alive()]
        self.assertEqual(len(setups), 1)
        gate.set()
        line = manager.ensure_within(str(root), 5)
        self.assertIn("Dev environment: ready", line)
        self.assertEqual(len([argv for argv in calls if "pip" in argv]), 1)

    def test_a_quick_setup_is_reported_in_the_same_turn(self):
        runner, root = FakeRunner(), folder(**{"pyproject.toml": PYPROJECT})
        manager = dv.DevenvManager(dv.DevenvSettings(), runner, posix=True, python="python3")
        self.assertIn("Dev environment: ready", manager.ensure_within(str(root), 5))
        self.assertEqual(manager.ensure_within(str(root), 0), manager.ensure(str(root)))

    def test_a_resync_removes_the_old_marker_before_it_installs(self):
        """A re-sync (a changed uv.lock) kept the old marker until its last step, so a turn
        told to wait for the file saw it at once and ran tests against a half-synced venv."""
        root = folder(**{"pyproject.toml": PYPROJECT, "uv.lock": "lock",
                         ".venv__pyvenv.cfg": "home = /usr", f".venv__{dv.STARTED}": ""})
        (root / ".venv" / dv.MARKER).write_text(f"uv {dv._lock_digest(root)}\n")
        (root / "uv.lock").write_text("a newer lock")
        plan = dv.auto_plan(root, posix=True, python="python3", has_uv=True)
        sync = plan.steps.index(["uv", "sync", "--all-extras", "--frozen", "--quiet"])
        for step in plan.steps[:sync]:                  # run what comes before the install
            subprocess.run([sys.executable, *step[1:]], cwd=root, check=True)
        self.assertFalse((root / ".venv" / dv.MARKER).exists())
        self.assertTrue((root / ".venv" / dv.STARTED).exists())

    def test_pending_line_never_names_a_stale_marker_before_the_claim_runs(self):
        """#809: while the claim step has not yet unlinked the old marker, pending_line must
        not tell the turn to wait for .venv/MARKER (it would see the stale file at once)."""
        root = folder(**{"pyproject.toml": PYPROJECT, "uv.lock": "lock",
                         ".venv__pyvenv.cfg": "home = /usr", f".venv__{dv.STARTED}": ""})
        (root / ".venv" / dv.MARKER).write_text(f"uv {dv._lock_digest(root)}\n")
        (root / "uv.lock").write_text("a newer lock")
        claim_gate = threading.Event()
        claim_done = threading.Event()
        sync_gate = threading.Event()

        def runner(where, argv, timeout):
            if argv[:1] == ["uv"] and argv[1:2] == ["--version"]:
                return 0, "uv 0.5.0"
            if len(argv) >= 2 and argv[1] == "-c":
                claim_gate.wait(10)
                subprocess.run([sys.executable, *argv[1:]], cwd=where, check=True)
                return 0, ""
            if argv[:2] == ["uv", "sync"]:
                claim_done.set()
                sync_gate.wait(10)
                return 0, ""
            return 0, ""

        manager = dv.DevenvManager(dv.DevenvSettings(), runner, posix=True, python="python3")
        try:
            started = time.monotonic()
            before_claim = manager.ensure_within(str(root), 0)
            self.assertLess(time.monotonic() - started, 1.0)
            self.assertIn("still setting up", before_claim)
            self.assertTrue((root / ".venv" / dv.MARKER).is_file())
            self.assertNotIn(dv.MARKER, before_claim)

            claim_gate.set()
            self.assertTrue(claim_done.wait(5))
            after_claim = manager.ensure_within(str(root), 0)
            self.assertFalse((root / ".venv" / dv.MARKER).exists())
            self.assertIn(f".venv/{dv.MARKER}", after_claim)
        finally:
            claim_gate.set()
            sync_gate.set()

    def _slow(self, setup, root):
        gate = threading.Event()

        def runner(where, argv, timeout):
            if argv[:1] == ["uv"]:
                return 127, ""
            if argv[1:3] != ["-m", "venv"] and not (
                    argv[0].endswith(("python", "python3", "python.exe")) and "-c" in argv):
                gate.wait(10)
            return 0, ""
        manager = dv.DevenvManager(dv.DevenvSettings(setup=setup), runner, posix=True,
                                   python="python3")
        try:
            return manager.ensure_within(str(root), 0.2)
        finally:
            gate.set()

    def test_a_setup_that_writes_no_marker_does_not_promise_one(self):
        for setup, root in (("make dev", folder()),
                            ("auto", folder(**{"package.json": "{}"}))):
            line = self._slow(setup, root)
            self.assertIn("still setting up", line)
            self.assertNotIn(dv.MARKER, line)
            self.assertNotIn("pytest", line)

    def test_a_python_setup_names_its_marker(self):
        line = self._slow("auto", folder(**{"pyproject.toml": PYPROJECT}))
        self.assertIn(f".venv/{dv.MARKER}", line)

    def test_nothing_to_set_up_says_nothing(self):
        manager = dv.DevenvManager(dv.DevenvSettings(), FakeRunner(), posix=True,
                                   python="python3")
        self.assertEqual(manager.ensure_within(str(folder(**{"README.md": "hi"})), 5), "")

    def test_nothing_to_set_up_says_nothing_even_with_a_zero_wait(self):
        """QA on #804: a zero wait could return before the plan was made, and a folder with
        nothing to install was told it was "still setting up"."""
        for _ in range(50):
            manager = dv.DevenvManager(dv.DevenvSettings(), FakeRunner(), posix=True,
                                       python="python3")
            self.assertEqual(manager.ensure_within(str(folder(**{"README.md": "hi"})), 0), "")


class TestSandboxRun(unittest.TestCase):

    def test_runs_as_the_agent_in_the_mapped_folder(self):
        root = tempfile.mkdtemp()
        work = Path(root) / ".swarmly-worktrees" / "topic-1"
        work.mkdir(parents=True)
        box = sb.DockerSandbox(sb.parse_settings({"backend": "docker"}, roots=[root]), "Codex")
        seen = []
        with mock.patch.object(box, "ensure_sync"), mock.patch.object(
                box, "_docker", lambda *a, **k: seen.append(a) or (0, "done", "")):
            code, out = box.run(str(work), ["python3", "-m", "venv", ".venv"],
                                env={"GH_TOKEN": "x", "SECRET": "y"})
        self.assertEqual((code, out), (0, "done"))
        args = seen[0]
        self.assertEqual(args[:3], ("exec", "-w", box.map_cwd(str(work))))
        self.assertTrue(args[2].endswith("/.swarmly-worktrees/topic-1"))
        self.assertIn("GH_TOKEN", args)
        self.assertNotIn("SECRET", args)
        self.assertNotIn("-u", args)                                 # never root
        self.assertEqual(args[-4:], ("python3", "-m", "venv", ".venv"))
        self.assertIn("/usr/bin/timeout", args)              # nothing outlives its budget

    def test_an_unmounted_folder_is_refused(self):
        box = sb.DockerSandbox(sb.parse_settings({"backend": "docker"},
                                                 roots=[tempfile.mkdtemp()]), "Codex")
        code, out = box.run(tempfile.mkdtemp(), ["true"])
        self.assertEqual(code, 1)
        self.assertIn("not mounted", out)


class TestTheTurnIsTold(unittest.TestCase):

    def test_the_line_reaches_the_prompt(self):
        channel = make_channel()
        fake = mock.Mock()
        fake.settings = dv.DevenvSettings(wait=7.0)
        fake.ensure_within.return_value = "Dev environment: ready (x)."
        channel.__dict__["_devenv"] = fake
        incoming = IncomingMessage(text="hello", author_alias="admin")
        out = asyncio.run(channel._with_dev_env(incoming, "/some/folder"))
        self.assertTrue(out.text.endswith("Dev environment: ready (x)."))
        fake.ensure_within.assert_called_once_with("/some/folder", 7.0)

    def test_a_reviewer_or_a_review_task_gets_the_full_suite_brief(self):
        def fake_line(folder, wait, *, role="", reviewing=False):
            scope = (dv.REVIEWER_TEST_SCOPE
                     if reviewing or "reviewer" in role else dv.DEVELOPER_TEST_SCOPE)
            return f"Dev environment: ready (Python; {scope})."

        for role, text in (("reviewer", "hello"), ("developer", "please review PR #12")):
            with self.subTest(role=role, text=text):
                channel = make_channel(make_config(agent={"role": role}))
                fake = mock.Mock()
                fake.settings = dv.DevenvSettings(wait=0.0)
                fake.ensure_within.side_effect = fake_line
                channel.__dict__["_devenv"] = fake
                incoming = IncomingMessage(text=text, author_alias="Codex")
                out = asyncio.run(channel._with_dev_env(incoming, "/some/folder"))
                self.assertIn("AGENTS.md §1", out.text)
                self.assertIn("affected test files locally", out.text)
                self.assertIn("when CI cannot run", out.text)
                self.assertNotIn("leave the full suite to CI", out.text)

        channel = make_channel()
        fake = mock.Mock()
        fake.settings = dv.DevenvSettings(wait=0.0)
        fake.ensure_within.side_effect = fake_line
        channel.__dict__["_devenv"] = fake
        incoming = IncomingMessage(text="hello", author_alias="Codex",
                                   role_brief="reviewer: reviews pull requests")
        out = asyncio.run(channel._with_dev_env(incoming, "/some/folder"))
        self.assertIn("AGENTS.md §1", out.text)

        channel = make_channel(make_config(agent={"role": "developer"}))
        fake = mock.Mock()
        fake.settings = dv.DevenvSettings(wait=0.0)
        fake.ensure_within.side_effect = fake_line
        channel.__dict__["_devenv"] = fake
        incoming = IncomingMessage(text="fix #12", author_alias="Codex")
        out = asyncio.run(channel._with_dev_env(incoming, "/some/folder"))
        self.assertIn("affected test files", out.text)
        self.assertIn("leave the full suite to CI", out.text)

    def test_only_a_review_request_counts_as_a_review_turn(self):
        for text in ("please review PR #12", "please review and QA PR #860 at head abc",
                     "review #12", "review the PR"):
            self.assertTrue(dv.is_review_turn(text), text)
        for text in ("Reviewed PR #862 at 4a85bfc", "fix review comments on PR #860",
                     "the reviewer will check it", "fix #12"):
            self.assertFalse(dv.is_review_turn(text), text)

    def test_auto_makes_a_manager_and_the_env_switch_turns_it_off(self):
        with mock.patch.dict(os.environ, {"SWARMLY_DEVENV": ""}):
            manager = make_channel()._devenv_manager()
        self.assertIsInstance(manager, dv.DevenvManager)
        self.assertEqual(manager.settings.setup, "auto")
        with mock.patch.dict(os.environ, {"SWARMLY_DEVENV": "off"}):
            self.assertIsNone(make_channel()._devenv_manager())

    def test_off_leaves_the_prompt_alone(self):
        channel = make_channel(make_config(devenv={"setup": "off"}))
        incoming = IncomingMessage(text="hello", author_alias="admin")
        self.assertIs(asyncio.run(channel._with_dev_env(incoming, "/x")), incoming)


if __name__ == "__main__":
    unittest.main()
