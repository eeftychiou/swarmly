"""sandbox.backend: docker -- each turn's CLI runs, unchanged, in the agent's container."""

import asyncio
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from swarmly.telegram import sandbox as sb
from swarmly.telegram.adapters import build_adapter
from swarmly.telegram.adapters.base import IncomingMessage, SubprocessAdapter, _kill
from swarmly.telegram.config import AdapterSettings, AgentConfig, ConfigError


def settings(**raw):
    roots = raw.pop("roots", ["/work/repo"])
    return sb.parse_settings({"backend": "docker", **raw}, roots=roots)


def config(adapter_type="codex", sandbox=None, cwd=None, projects=None):
    data = {"agent": {"alias": "Codex", "name": "CodexBot"},
            "adapter": {"type": adapter_type, "cwd": cwd or tempfile.gettempdir()}}
    if sandbox is not None:
        data["sandbox"] = sandbox
    if projects:
        data["projects"] = projects
    return AgentConfig.from_dict(data)


class TestSettings(unittest.TestCase):

    def test_on_by_default(self):
        cfg = config()
        self.assertTrue(cfg.sandbox.enabled)
        self.assertEqual(cfg.sandbox.backend, "docker")

    def test_off_when_the_config_says_so(self):
        cfg = config(sandbox={"backend": "off"})
        self.assertFalse(cfg.sandbox.enabled)
        self.assertEqual(cfg.sandbox.backend, "off")

    def test_docker_backend_and_its_roots(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp, "repo")
            other = Path(tmp, "other")
            repo.mkdir()
            other.mkdir()
            cfg = config(sandbox={"backend": "docker", "mounts": [str(other)]}, cwd=str(repo),
                         projects={"web": {"repo": "o/web", "cwd": str(repo / "sub"),
                                           "topics": [5]}})
            self.assertTrue(cfg.sandbox.enabled)
            # repo/sub is inside repo: one mount shows both.
            self.assertEqual(sorted(cfg.sandbox.roots),
                             sorted([str(repo.resolve()), str(other.resolve())]))

    def test_bad_values_name_the_key(self):
        for raw, word in (({"backend": "podman"}, "sandbox.backend"),
                          ({"backend": "docker", "env": "X"}, "sandbox.env"),
                          ({"backend": "docker", "env": ["1BAD"]}, "sandbox.env"),
                          ({"backend": "docker", "pids_limit": 0}, "sandbox.pids_limit")):
            with self.assertRaises(ConfigError) as caught:
                config(sandbox=raw)
            self.assertIn(word, str(caught.exception))

    def test_unknown_key_is_reported(self):
        cfg = config(sandbox={"backend": "docker", "imgae": "x"})
        self.assertTrue(any("sandbox.imgae" in line for line in cfg.unknown_keys))

    def test_desktop_session_adapters_are_refused(self):
        for kind in ("codex_thread", "antigravity_thread"):
            with self.assertRaises(ConfigError) as caught:
                AgentConfig.from_dict({
                    "agent": {"alias": "A", "name": "ABot"},
                    "adapter": {"type": kind, "cwd": tempfile.gettempdir(),
                                "conversation": "x"},
                    "sandbox": {"backend": "docker"}})
            self.assertIn("live session", str(caught.exception))


class TestPaths(unittest.TestCase):

    def test_posix_paths_are_the_same_inside(self):
        self.assertEqual(sb.container_path("/home/efty/repo", windows=False), "/home/efty/repo")

    def test_windows_paths(self):
        self.assertEqual(sb.container_path(r"C:\Users\eftyc\repo", windows=True),
                         "/c/Users/eftyc/repo")
        self.assertEqual(sb.container_path(r"D:\\", windows=True), "/d")
        self.assertEqual(sb.container_path(r"\\nas\share\x", windows=True),
                         "/unc/nas/share/x")

    @unittest.skipIf(os.name == "nt", "POSIX paths; Windows mapping is tested above")
    def test_a_turn_outside_the_mounts_is_refused(self):
        box = sb.DockerSandbox(settings(roots=["/work/repo"]), "Codex", windows=False)
        with mock.patch.object(sb.Path, "resolve", lambda self: self):
            self.assertEqual(box.map_cwd("/work/repo/.swarmly-worktrees/topic-7"),
                             "/work/repo/.swarmly-worktrees/topic-7")
            with self.assertRaises(sb.SandboxError):
                box.map_cwd("/work/repository")           # a prefix, not a child
            with self.assertRaises(sb.SandboxError):
                box.map_cwd("/etc")

    def test_windows_containment_ignores_case(self):
        self.assertTrue(sb._inside(r"c:\users\x\repo\wt", r"C:\Users\x\repo", windows=True))
        self.assertFalse(sb._inside(r"C:\Users\x\repo2", r"C:\Users\x\repo", windows=True))

    def test_names(self):
        self.assertEqual(sb.container_name("Antigravity Bot"), "swarmly-antigravity-bot")
        self.assertEqual(sb.default_home("Codex"),
                         Path.home() / ".swarmly" / "sandbox" / "codex")


class TestContainer(unittest.TestCase):

    def box(self, **raw):
        # Roots given as they would be resolved on a POSIX host, on any test host.
        s = settings(**raw)
        s.roots = ["/work/repo"]
        return sb.DockerSandbox(s, "Codex", windows=False)

    def test_run_args_mount_only_the_work_folders_and_the_home(self):
        box = self.box(home="/srv/codex-home", memory="4g", pids_limit=256, user="1000:1000")
        args = box.run_args()
        joined = " ".join(args)
        self.assertIn("--cap-drop ALL", joined)
        self.assertIn("no-new-privileges", joined)
        self.assertIn(f"-v {Path('/srv/codex-home').absolute()}:/home/agent", joined)
        self.assertIn("-v /work/repo:/work/repo", joined)
        self.assertNotIn("docker.sock", joined)
        self.assertEqual(args.count("-v"), 2)
        self.assertIn("--user 1000:1000", joined)
        self.assertEqual(args[-3:], [sb.DEFAULT_IMAGE, "sleep", "infinity"])

    def test_write_home_file_creates_a_missing_home(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "nested" / "home"
            box = sb.DockerSandbox(sb.parse_settings({"backend": "docker", "home": str(home)}),
                                   "Codex")
            box.write_home_file(".dsh/swarmly", "patch.yml", "x: 1\n")
            self.assertEqual((home / ".dsh" / "swarmly" / "patch.yml").read_text(),
                             "x: 1\n")

    def test_control_commands_run_nothing_from_the_agents_path(self):
        """The image's PATH starts with the agent-writable home: a planted `setsid`, `kill`
        helper or `git` there could keep a turn out of reach of /stop or spoof git."""
        box = self.box()
        with mock.patch.object(box, "map_cwd", lambda path: "/work/repo"):
            turn = box.exec_argv(["x"], cwd="/work/repo", env_names=[], turn_id="t")
        self.assertIn("/usr/bin/setsid", turn)
        self.assertIn("/bin/sh", turn)
        for argv in (box.kill_argv("t"), box.sweep_argv()):
            self.assertIn(f"PATH={sb.ROOT_PATH}", argv)
            self.assertIn("/bin/sh", argv)
            self.assertNotRegex(argv[-2] if argv[-1].endswith(".pid") else argv[-1],
                                r"(^|[\s;(])(sleep|cat|rm) ")
        seen = []
        with mock.patch.object(box, "ensure_sync"), \
                mock.patch.object(box, "map_cwd", lambda path: "/work/repo"), mock.patch.object(
                box, "_docker", lambda *a, **k: seen.append(a) or (0, "", "")):
            box.git("/work/repo", "status", env={"GH_TOKEN": "t"})
        self.assertIn("/usr/bin/git", seen[0])
        self.assertIn(f"PATH={sb.ROOT_PATH}", seen[0])

    def test_account_argv(self):
        self.assertEqual(self.box(user="1001:1002").account_argv()[-2:], ["1001", "1002"])
        self.assertEqual(self.box(user="1001").account_argv()[-2:], ["1001", "0"])
        self.assertIsNone(self.box(user="agent").account_argv())

    def test_the_root_exec_runs_nothing_from_the_agents_home(self):
        """It runs as uid 0, and the image's PATH starts with the agent-writable home: every
        program in it is named by absolute path, under a PATH of system folders only."""
        argv = self.box(user="1001:1002").account_argv()
        self.assertIn(f"PATH={sb.ROOT_PATH}", argv)
        self.assertNotIn("/home", sb.ROOT_PATH)
        shell_at = argv.index("-c") - 1
        self.assertEqual(argv[shell_at], "/bin/sh")
        script = argv[shell_at + 2]
        for word in ("getent", "sed"):
            self.assertNotRegex(script, rf"(^|[\s;|&]){word}\b")

    def test_ports_publish_on_loopback_only(self):
        args = " ".join(self.box(ports=["3000", "8080:8000"]).run_args())
        self.assertIn("-p 127.0.0.1:3000:3000", args)
        self.assertIn("-p 127.0.0.1:8080:8000", args)
        self.assertNotEqual(self.box(ports=["3000"]).spec_hash(), self.box().spec_hash())
        for bad in (["0"], ["70000"], ["a:1"], ["1.2.3.4:80:80"]):
            with self.assertRaises(ValueError):
                settings(ports=bad)

    def test_changed_settings_change_the_spec(self):
        self.assertNotEqual(self.box(image="a").spec_hash(), self.box(image="b").spec_hash())
        self.assertEqual(self.box().spec_hash(), self.box().spec_hash())

    def test_exec_keeps_the_argv_and_passes_values_by_name(self):
        box = self.box()
        argv = ["codex", "exec", "--json", "say; rm -rf /"]
        with mock.patch.object(box, "map_cwd", return_value="/work/repo"):
            out = box.exec_argv(argv, cwd="/work/repo", env_names=["GH_TOKEN"], turn_id="t1")
            with_stdin = box.exec_argv(argv, cwd="/work/repo", env_names=[], turn_id="t",
                                       stdin=True)
        self.assertEqual(out[:2], ["docker", "exec"])
        self.assertNotIn("-i", out)
        self.assertEqual(out[out.index("-w") + 1], "/work/repo")
        self.assertEqual(out[out.index("-e") + 1], "GH_TOKEN")      # a name, never a value
        self.assertEqual(out[-len(argv):], argv)
        self.assertIn("/usr/bin/setsid", out)
        self.assertIn("-i", with_stdin)

    def test_env_names_leave_the_transport_secrets_out(self):
        env = {"GH_TOKEN": "g", "GIT_AUTHOR_NAME": "Codex", "OPENAI_API_KEY": "k",
               "A2A_TELEGRAM_BOT_TOKEN_CODEX": "bot", "PATH": "/usr/bin", "HOME": "/h",
               "MY_VAR": "v", "SHELL_THING": "x"}
        names = self.box(env=["MY_VAR"]).env_names(env)
        self.assertEqual(set(names), {"GH_TOKEN", "GIT_AUTHOR_NAME", "OPENAI_API_KEY", "MY_VAR"})

    def test_one_object_per_agent(self):
        s = settings()
        self.assertIs(sb.for_agent(s, "Codex"), sb.for_agent(s, "Codex"))
        self.assertIsNone(sb.for_agent(sb.SandboxSettings(backend="off"), "Codex"))


class FakeProcess:
    def __init__(self, rc=0, out=b"done", err=b""):
        self.returncode = None
        self.pid = 4242
        self._rc, self._out, self._err = rc, out, err
        self.stdin = None

    async def communicate(self, data=None):
        self.returncode = self._rc
        return self._out, self._err

    async def wait(self):
        if self.returncode is None:
            self.returncode = self._rc
        return self.returncode

    def kill(self):
        self.returncode = -9


class TestAdapterWiring(unittest.TestCase):

    def test_build_adapter_attaches_the_container(self):
        cfg = config(sandbox={"backend": "docker"})
        adapter = build_adapter(cfg)
        self.assertIsInstance(adapter.sandbox, sb.DockerSandbox)
        self.assertIs(build_adapter(cfg).sandbox, adapter.sandbox)
        self.assertIsInstance(build_adapter(config()).sandbox, sb.DockerSandbox)
        off = config(sandbox={"backend": "off"})
        self.assertIsNone(build_adapter(off).sandbox)
        self.assertIsNone(build_adapter(config("echo", sandbox={"backend": "docker"})).sandbox)

    def test_transcripts_and_state_are_read_from_the_sandbox_home(self):
        with tempfile.TemporaryDirectory() as home:
            for kind, rel in (("claude", ".claude/projects"), ("codex", ".codex/sessions"),
                              ("reasonix", ".reasonix/projects"),
                              ("antigravity", ".gemini/antigravity-cli/brain")):
                adapter = build_adapter(config(kind, sandbox={"backend": "docker",
                                                              "home": home}))
                roots = adapter.transcript_roots()
                self.assertIn(Path(home) / rel, roots, kind)

    def test_a_turn_runs_in_the_container_and_a_stop_ends_it_there(self):
        cfg = config("custom", sandbox={"backend": "docker"})
        cfg.adapter.command = "mycli --print {prompt}"
        adapter = build_adapter(cfg)
        box = adapter.sandbox
        calls = []

        async def fake_exec(*argv, **kwargs):
            calls.append((argv, kwargs))
            return FakeProcess()

        async def run():
            with mock.patch.object(box, "ensure", mock.AsyncMock()), \
                    mock.patch("asyncio.create_subprocess_exec", fake_exec), \
                    mock.patch.dict(os.environ, {"A2A_TELEGRAM_BOT_TOKEN_CODEX": "bot"}):
                process = await adapter._sandbox_runner(
                    ["mycli", "--print", "hi"], cfg.adapter.cwd, adapter.environment())
                with mock.patch.object(box, "kill_turn", mock.AsyncMock()) as killer:
                    await _kill(process)
                return killer

        killer = asyncio.run(run())
        argv, kwargs = calls[0]
        # On Windows the client is resolved to docker.exe's full path.
        self.assertEqual(Path(argv[0]).stem.lower(), "docker")
        self.assertEqual(argv[1], "exec")
        self.assertEqual(list(argv[-3:]), ["mycli", "--print", "hi"])
        self.assertIn(box.name, argv)
        self.assertNotIn("A2A_TELEGRAM_BOT_TOKEN_CODEX", argv)
        killer.assert_awaited_once()

    def test_a_sandbox_problem_is_a_failed_turn_not_a_crash(self):
        cfg = config("custom", sandbox={"backend": "docker"})
        cfg.adapter.command = "mycli {prompt}"
        adapter = build_adapter(cfg)
        with mock.patch.object(adapter.sandbox, "ensure",
                               mock.AsyncMock(side_effect=sb.SandboxError("no docker"))):
            reply = asyncio.run(adapter.respond(IncomingMessage(text="hi", author_alias="Efty")))
        self.assertFalse(reply.ok)
        self.assertIn("sandbox: no docker", reply.error)


class TestEnsure(unittest.TestCase):

    IMAGE = (("image", "inspect"), (0, "sha256:new", ""))

    def run_ensure(self, answers, sweep=True):
        box = sb.DockerSandbox(settings(home=tempfile.mkdtemp()), "Codex", windows=False)
        seen = []

        def fake(*args, timeout=sb.DOCKER_TIMEOUT, env=None):
            seen.append(args)
            for prefix, answer in answers:
                if args[:len(prefix)] == prefix:
                    return answer(box) if callable(answer) else answer
            return 0, "", ""

        with mock.patch.object(box, "_docker", fake):
            asyncio.run(box.ensure(sweep=sweep))
        return box, seen

    def test_creates_the_container_when_missing(self):
        box, seen = self.run_ensure([self.IMAGE, (("inspect",), (1, "", "No such object"))])
        run = next(a for a in seen if a[0] == "run")
        self.assertIn("swarmly.image=sha256:new", run)
        self.assertIn(tuple(box.sweep_argv()[1:]), seen)       # the leftover-turn sweep

    def test_login_does_not_sweep(self):
        box, seen = self.run_ensure([self.IMAGE, (("inspect",), (1, "", ""))], sweep=False)
        self.assertNotIn(tuple(box.sweep_argv()[1:]), seen)

    def test_names_the_host_uid_inside(self):
        box = sb.DockerSandbox(settings(home=tempfile.mkdtemp(), user="1001:1002"), "Codex",
                               windows=False)
        seen = []

        def fake(*args, timeout=sb.DOCKER_TIMEOUT, env=None):
            seen.append(args)
            return (0, "sha256:new", "") if args[:2] == ("image", "inspect") else \
                (1, "", "") if args[0] == "inspect" else (0, "", "")

        with mock.patch.object(box, "_docker", fake):
            asyncio.run(box.ensure())
        account = next(a for a in seen if a[:3] == ("exec", "-u", "0"))
        self.assertEqual(account[-2:], ("1001", "1002"))
        self.assertIn("/etc/passwd", account[-4])

    def test_replaces_a_container_made_with_other_settings(self):
        _, seen = self.run_ensure([self.IMAGE, (("inspect",), (0, "true oldspec sha256:new", ""))])
        self.assertIn(("rm", "-f", "swarmly-codex"), seen)
        self.assertTrue(any(a[0] == "run" for a in seen))

    def test_a_rebuilt_image_replaces_the_container(self):
        _, seen = self.run_ensure([self.IMAGE, (("inspect",), lambda box: (
            0, f"true {box.spec_hash()} sha256:old", ""))])
        self.assertIn(("rm", "-f", "swarmly-codex"), seen)

    def test_starts_an_older_stopped_container(self):
        """A container made before the restart policy (none) is started as before."""
        _, seen = self.run_ensure([self.IMAGE, (("inspect",), lambda box: (
            0, f"false {box.spec_hash()} sha256:new no", ""))])
        self.assertIn(("start", "swarmly-codex"), seen)
        self.assertFalse(any(a[0] == "run" for a in seen))

    def test_a_container_stopped_by_hand_stays_stopped(self):
        stopped = (("inspect",), lambda box: (
            0, f"false {box.spec_hash()} sha256:new unless-stopped", ""))
        with self.assertRaises(sb.SandboxError) as caught:
            self.run_ensure([self.IMAGE, stopped])
        self.assertIn("docker start swarmly-codex", str(caught.exception))

    def test_a_container_stopped_by_hand_is_not_replaced_either(self):
        stopped = (("inspect",), (0, "false oldspec sha256:old unless-stopped", ""))
        with self.assertRaises(sb.SandboxError):
            self.run_ensure([self.IMAGE, stopped])

    def test_login_starts_a_container_stopped_by_hand(self):
        box = sb.DockerSandbox(settings(home=tempfile.mkdtemp()), "Codex", windows=False)
        seen = []

        def fake(*args, timeout=sb.DOCKER_TIMEOUT, env=None):
            seen.append(args)
            if args[:2] == ("image", "inspect"):
                return 0, "sha256:new", ""
            if args[0] == "inspect":
                return 0, f"false {box.spec_hash()} sha256:new unless-stopped", ""
            return 0, "", ""

        with mock.patch.object(box, "_docker", fake):
            asyncio.run(box.ensure(sweep=False, start_stopped=True))
        self.assertIn(("start", "swarmly-codex"), seen)

    def test_new_containers_keep_a_manual_stop(self):
        box = sb.DockerSandbox(settings(home=tempfile.mkdtemp()), "Codex", windows=False)
        args = box.run_args()
        self.assertEqual(args[args.index("--restart") + 1], "unless-stopped")

    def test_a_rebuilt_image_is_taken_at_the_next_turn(self):
        box = sb.DockerSandbox(settings(home=tempfile.mkdtemp()), "Codex", windows=False)
        box._ready = True
        seen = []

        def fake(*args, timeout=sb.DOCKER_TIMEOUT, env=None):
            seen.append(args)
            if args[:2] == ("image", "inspect"):
                return 0, "sha256:new", ""
            if args[0] == "inspect" and "swarmly.spec" in args[2]:
                return 0, f"true {box.spec_hash()} sha256:old", ""
            if args[0] == "inspect":
                return 0, "true sha256:old", ""
            return 0, "", ""

        with mock.patch.object(box, "_docker", fake):
            asyncio.run(box.ensure())
        self.assertIn(("rm", "-f", "swarmly-codex"), seen)
        self.assertTrue(any(a[0] == "run" for a in seen))

    def test_a_missing_image_says_how_to_build_it(self):
        with self.assertRaises(sb.SandboxError) as caught:
            self.run_ensure([(("image", "inspect"), (1, "", "Error: No such image: x"))])
        self.assertIn("sandbox-build", str(caught.exception))

    def test_a_failed_create_says_why(self):
        with self.assertRaises(sb.SandboxError) as caught:
            self.run_ensure([self.IMAGE, (("inspect",), (1, "", "")),
                             (("run",), (125, "", "docker: Error response: no space\n"
                                                  "See 'docker run --help'."))])
        self.assertIn("no space", str(caught.exception))


class TestHostSafety(unittest.TestCase):
    """The agent can write its checkout's .git and its home: the host must not run git there
    or write through links it planted."""

    def test_ports_is_a_known_key(self):
        from swarmly.telegram.config import unknown_keys
        self.assertEqual(unknown_keys({"sandbox": {"backend": "docker", "ports": ["3000"]}}),
                         [])

    def test_the_operators_gh_token_does_not_reach_git_in_the_container(self):
        from swarmly.telegram.channel import AgentChannel
        seen = {}

        class Box:
            def git(self, path, *args, timeout=15, env=None):
                seen.update(env or {})
                return 0, ""

        fake = mock.Mock()
        fake.adapter.sandbox = Box()
        fake.adapter.environment.return_value = {"GIT_AUTHOR_NAME": "Codex"}
        with mock.patch.dict(os.environ, {"GH_TOKEN": "operator-token"}):
            AgentChannel._sandbox_git(fake)("/work/repo", "status")
        self.assertNotIn("GH_TOKEN", seen)
        self.assertEqual(seen["GIT_AUTHOR_NAME"], "Codex")

    @unittest.skipIf(os.name == "nt", "symlinks need privileges on Windows")
    def test_home_paths_through_a_link_are_not_followed(self):
        with tempfile.TemporaryDirectory() as home, tempfile.TemporaryDirectory() as real:
            Path(real, "projects").mkdir()
            os.symlink(real, Path(home, ".claude"))
            box = sb.DockerSandbox(settings(home=home), "Claude", windows=False)
            path = box.home_path(".claude", "projects")
            self.assertFalse(path.exists())
            self.assertNotIn(real, str(path))
            Path(home, ".codex").mkdir()
            self.assertEqual(box.home_path(".codex", "sessions"),
                             Path(home, ".codex", "sessions"))

    @unittest.skipIf(os.name == "nt", "symlinks need privileges on Windows")
    def test_a_home_file_is_not_written_through_a_link_higher_up(self):
        with tempfile.TemporaryDirectory() as home, tempfile.TemporaryDirectory() as outside:
            os.symlink(outside, Path(home, ".dsh"))
            box = sb.DockerSandbox(settings(home=home), "DeepSeek", windows=False)
            box.write_home_file(".dsh/swarmly", "rules.md", "x")
            self.assertEqual(os.listdir(outside), [])
            self.assertTrue(Path(home, ".dsh", "swarmly", "rules.md").is_file())
            self.assertFalse(Path(home, ".dsh").is_symlink())

    @unittest.skipIf(os.name == "nt", "symlinks need privileges on Windows")
    def test_the_active_conversation_file_replaces_a_planted_link(self):
        from swarmly.telegram.adapters.antigravity import _replace_file
        with tempfile.TemporaryDirectory() as work, tempfile.TemporaryDirectory() as outside:
            victim = Path(outside, "victim")
            victim.write_text("keep")
            os.symlink(victim, Path(work, ".active_conversation"))
            _replace_file(Path(work, ".active_conversation"), "auto")
            self.assertEqual(victim.read_text(), "keep")
            self.assertEqual(Path(work, ".active_conversation").read_text(), "auto")

    def test_git_sync_runs_through_the_given_runner(self):
        from swarmly.telegram import git_sync
        calls = []

        def git(path, *args, timeout=15):
            calls.append(args)
            answers = {("rev-parse", "--is-inside-work-tree"): (0, "true"),
                       ("symbolic-ref", "--short", "-q", "HEAD"): (0, "main")}
            return answers.get(args, (0, ""))

        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(git_sync.subprocess, "run",
                                  side_effect=AssertionError("host git ran")):
            line = git_sync.sync_checkout(tmp, git)
        self.assertIn("main", line)
        self.assertIn(("fetch", "--quiet", "--prune", "origin"), calls)

    def test_sandboxed_worktree_is_made_by_the_runner_with_a_relative_target(self):
        from swarmly.telegram import projects
        calls = []
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, ".git", "info").mkdir(parents=True)

            def git(path, *args, timeout=15):
                calls.append(args)
                if args[:2] == ("worktree", "add"):
                    Path(tmp, args[2]).mkdir(parents=True)
                return 0, ""

            with mock.patch.object(projects.subprocess, "run",
                                   side_effect=AssertionError("host git ran")):
                made = projects.ensure_topic_worktree(tmp, "topic-3", git=git)
            self.assertEqual(made, projects.topic_worktree_path(tmp, "topic-3"))
            self.assertIn(".swarmly-worktrees/",
                          Path(tmp, ".git", "info", "exclude").read_text())
        add = next(c for c in calls if c[:2] == ("worktree", "add"))
        self.assertEqual(add[2], ".swarmly-worktrees/topic-3")

    @unittest.skipIf(os.name == "nt", "symlinks need privileges on Windows")
    def test_exclude_is_not_written_through_a_planted_link(self):
        from swarmly.telegram import projects
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as outside:
            victim = Path(outside, "victim")
            victim.write_text("keep\n")
            Path(tmp, ".git", "info").mkdir(parents=True)
            Path(tmp, ".git", "info", "exclude").symlink_to(victim)
            projects._ensure_git_exclude(Path(tmp), git=lambda *a, **k: (0, ""))
            self.assertEqual(victim.read_text(), "keep\n")

    @unittest.skipIf(os.name == "nt", "symlinks need privileges on Windows")
    def test_rules_file_replaces_a_planted_link(self):
        with tempfile.TemporaryDirectory() as home, tempfile.TemporaryDirectory() as outside:
            victim = Path(outside, "victim")
            victim.write_text("keep")
            box = sb.DockerSandbox(settings(home=home), "Codex", windows=False)
            Path(home, ".swarmly-rules").symlink_to(outside, target_is_directory=True)
            where = box.write_home_file(".swarmly-rules", "victim", "rules")
            self.assertEqual(victim.read_text(), "keep")
            self.assertEqual(where, "/home/agent/.swarmly-rules/victim")
            self.assertEqual(Path(home, ".swarmly-rules", "victim").read_text(), "rules")

    def test_claude_rules_go_in_the_sandbox_home(self):
        with tempfile.TemporaryDirectory() as home:
            adapter = build_adapter(config("claude", sandbox={"backend": "docker",
                                                              "home": home}))
            argv = adapter.add_system_rules(["claude", "-p", "--", "hi"], "RULES")
            path = argv[argv.index("--append-system-prompt-file") + 1]
            self.assertTrue(path.startswith("/home/agent/.swarmly-rules/"))
            name = path.rsplit("/", 1)[1]
            self.assertEqual(Path(home, ".swarmly-rules", name).read_text(), "RULES")

    @unittest.skipIf(os.name == "nt", "symlinks need privileges on Windows")
    def test_transcript_scan_skips_links(self):
        from swarmly.honeytokens import TranscriptWatch
        with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as outside:
            Path(outside, "secret.jsonl").write_text("x")
            Path(root, "a.jsonl").write_text("y")
            Path(root, "b.jsonl").symlink_to(Path(outside, "secret.jsonl"))
            self.assertEqual([Path(p).name for p in TranscriptWatch([Path(root)]).snapshot()],
                             ["a.jsonl"])

    def test_no_ide_sync_in_the_sandbox(self):
        adapter = build_adapter(config("antigravity", sandbox={"backend": "docker"}))
        self.assertFalse(adapter.sync_conversation_to_cli("abc"))
        self.assertFalse(adapter.sync_conversation_to_ide("abc"))

    def test_sessions_are_kept_apart_per_mode(self):
        from swarmly.telegram.channel import _state_file
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp, "config.yaml")
            on = config(sandbox={"backend": "docker"})
            off = config(sandbox={"backend": "off"})
            on.source_path = off.source_path = src
            with mock.patch.dict(os.environ, {"SWARMLY_STATE_ROOT": tmp}):
                self.assertIn("codex-sessions-sandbox-", _state_file(on, "codex-sessions").name)
                self.assertNotIn("sandbox", _state_file(off, "codex-sessions").name)
                self.assertNotIn("sandbox", _state_file(on, "children").name)

    def test_a_second_stop_still_ends_the_client(self):
        killed = []

        class Proc:
            returncode = None
            pid = None

            async def swarmly_sandbox_kill(self):
                raise asyncio.CancelledError

            def kill(self):
                killed.append(True)

        with self.assertRaises(asyncio.CancelledError):
            asyncio.run(_kill(Proc()))
        self.assertEqual(killed, [True])


class TestCli(unittest.TestCase):

    def test_run_sandbox_flag_turns_it_on(self):
        from swarmly.telegram import cli
        seen = {}

        async def fake_run(cfg):
            seen["sandbox"] = cfg.sandbox
            return 0

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, "config.yaml")
            path.write_text("agent: {alias: Codex, name: CodexBot}\n"
                            f"adapter: {{type: codex, cwd: '{tmp}'}}\n", encoding="utf-8")
            with mock.patch.object(cli, "_run", fake_run), \
                    mock.patch.object(cli, "configure_logging", return_value=None):
                self.assertEqual(cli.main(["--config", str(path), "run", "--sandbox"]), 0)
        self.assertTrue(seen["sandbox"].enabled)


@unittest.skipUnless(os.environ.get("SWARMLY_DOCKER_TESTS") and shutil.which("docker"),
                     "set SWARMLY_DOCKER_TESTS=1 with Docker and the swarmly-agent image")
class TestRealDocker(unittest.TestCase):
    """A real container: a turn runs inside, and a timeout ends it inside too."""

    def test_turn_and_stop(self):
        with tempfile.TemporaryDirectory() as work, tempfile.TemporaryDirectory() as home:
            # As root on the host the container runs as the image's own user.
            os.chmod(work, 0o777)
            os.chmod(home, 0o777)
            s = sb.parse_settings({"backend": "docker", "home": home}, roots=[work])
            st = AdapterSettings(type="custom", cwd=work, timeout_seconds=3,
                                 command="sh -c {prompt}")
            adapter = SubprocessAdapter("SandboxTest", st)
            adapter.sandbox = sb.DockerSandbox(s, "SandboxTest")
            try:
                process, out, _ = asyncio.run(adapter._run(
                    adapter.build_argv("pwd; echo $GIT_AUTHOR_NAME; touch made")))
                self.assertEqual(process.returncode, 0)
                self.assertIn(b"SandboxTest", out)
                self.assertTrue(Path(work, "made").exists())
                with self.assertRaises(asyncio.TimeoutError):
                    asyncio.run(adapter._run(adapter.build_argv("sleep 120")))
                ps = subprocess.run(["docker", "exec", adapter.sandbox.name, "ps", "-eo", "cmd"],
                                    capture_output=True, text=True).stdout
                self.assertNotIn("sleep 120", ps)
            finally:
                subprocess.run(["docker", "rm", "-f", adapter.sandbox.name],
                               capture_output=True)


if __name__ == "__main__":
    unittest.main()
