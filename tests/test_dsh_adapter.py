"""The DeepSeek Harness adapter: ``dsh --profile headless --json`` per message, the model in
a profile patch, one dsh session per topic, and plain-text session logs for the honeytoken
scan. The event shapes below are what dsh 0.2.2-rc.5 printed in a real run (2026-12-05)."""

import asyncio
import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from swarmly.telegram.adapters import DshAdapter, build_adapter
from swarmly.telegram.adapters.base import IncomingMessage
from swarmly.telegram.adapters.dsh import parse_events, patch_text
from swarmly.telegram.config import AgentConfig, model_problem
from swarmly.telegram.model_list import static_models
from tests.gitenv import git_env


def config(tmp, **adapter):
    return AgentConfig.from_dict({
        "agent": {"name": "deepseek_bot", "alias": "DeepSeek", "bot_token": "1:x",
                  "home_channel_id": -1, "admin_user_id": 1, "role": "developer"},
        "adapter": {"type": "dsh", "cwd": tmp, **adapter},
        "sandbox": {"backend": "off"}})


def run_output(session="session-0d75cc6f", text="hello", kind="completed"):
    reason = {"kind": kind} if kind == "completed" else {
        "kind": "error", "error": {"message": "DeepSeek Messages transport failed",
                                   "code": "TRANSPORT"}}
    events = [
        {"type": "session", "sessionId": session, "cwd": "/w"},
        {"type": "status", "phase": "turn_start", "turn": 1},
        {"type": "status", "phase": "step_start", "turn": 1, "step": 1},
        {"type": "tool_call", "callId": "t1", "tool": "read", "input": {"file_path": "/x"}},
        {"type": "tool_result", "callId": "t1", "status": "completed", "result": "1: x"},
        {"type": "status", "phase": "step_end", "turn": 1, "step": 1,
         "usage": {"inputTokens": 100, "outputTokens": 5, "totalTokens": 105}},
        {"type": "text", "text": text},
        {"type": "status", "phase": "step_end", "turn": 1, "step": 2,
         "usage": {"inputTokens": 120, "outputTokens": 7, "totalTokens": 127}},
        {"type": "status", "phase": "turn_end", "turn": 1, "reason": reason},
        {"type": "final", "sessionId": session, "reason": reason,
         "text": text if kind == "completed" else ""},
    ]
    return "\n".join(json.dumps(e) for e in events) + "\n"


def folder_key(path):
    return os.path.normcase(os.path.abspath(str(path)))


class Done:
    def __init__(self, out="", err="", returncode=0):
        self.out, self.err, self.returncode = out, err, returncode

    async def communicate(self):
        return self.out.encode(), self.err.encode()


class DshTest(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.home = Path(self.tmp.name) / "dsh-home"
        patcher = mock.patch.dict(os.environ, {"DSH_HOME": str(self.home)})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.tmp.cleanup)

    def adapter(self, runner=None, **settings):
        return build_adapter(config(self.tmp.name, **settings), runner=runner)

    def test_default_command_is_headless_json_with_a_patch_and_no_approvals(self):
        adapter = self.adapter()
        self.assertIsInstance(adapter, DshAdapter)
        argv = adapter.build_argv("-rm everything? no: say hi")
        self.assertEqual(argv[:3], ["dsh", "--profile", "headless"])
        self.assertEqual(argv[3], "--patch")
        self.assertIn("--json", argv)
        self.assertEqual(argv[argv.index("--permission-mode") + 1], "danger-full-access")
        self.assertEqual(argv[argv.index("--approval-policy") + 1], "never")
        self.assertNotIn("--model", argv)
        self.assertEqual(argv[-2:], ["--", "-rm everything? no: say hi"])
        patch = Path(argv[4])
        self.assertEqual(patch.parent, self.home / "swarmly")
        text = patch.read_text(encoding="utf-8")
        self.assertIn("compression: none", text)
        self.assertIn("dshHomePath('swarmly-sessions')", text)
        self.assertIn("id: session-title-llm", text)
        self.assertNotIn("agent-default-model", text)        # dsh's own default model

    def test_permission_levels(self):
        expected = {"strict": "workspace-write", "standard": "workspace-write",
                    "full": "danger-full-access"}
        for level, mode in expected.items():
            with self.subTest(level=level):
                argv = self.adapter(permissions=level).build_argv("x")
                self.assertEqual(argv[argv.index("--permission-mode") + 1], mode)
                self.assertEqual(argv[argv.index("--approval-policy") + 1], "never")

    def test_model_and_effort_go_into_the_patch_not_the_command_line(self):
        argv = self.adapter(model="deepseek-v4-pro", effort="xhigh").build_argv("x")
        self.assertNotIn("--model", argv)
        self.assertNotIn("--effort", argv)
        text = Path(argv[argv.index("--patch") + 1]).read_text(encoding="utf-8")
        self.assertIn("id: agent-default-model", text)
        self.assertIn("provider: deepseek-official", text)
        self.assertIn('model: "deepseek-v4-pro"', text)
        self.assertIn("reasoningEffort: max", text)          # dsh has no xhigh
        self.assertIn("reasoningEffort: high", patch_text(None, "high"))

    def test_a_topic_model_choice_reaches_the_patch(self):
        calls = []

        async def runner(argv, cwd, env, timeout):
            calls.append(list(argv))
            return Done(run_output())

        adapter = self.adapter(runner=runner, model="deepseek-flash")
        asyncio.run(adapter.respond(IncomingMessage(text="hi", author_alias="a",
                                                    model="deepseek-v4-pro")))
        text = Path(calls[0][calls[0].index("--patch") + 1]).read_text(encoding="utf-8")
        self.assertIn('model: "deepseek-v4-pro"', text)

    def test_model_names(self):
        for ok in ("deepseek-flash", "deepseek-v4-pro"):
            self.assertIsNone(model_problem("dsh", ok), ok)
        for bad in ("opus", "gpt-5", "DeepSeek-Pro", "mimo-pro", "two words"):
            self.assertIsNotNone(model_problem("dsh", bad), bad)
        self.assertEqual(static_models("dsh"), ["deepseek-flash", "deepseek-v4-pro"])

    def test_parse_output_reads_the_final_event_and_sums_the_usage(self):
        adapter = self.adapter()
        reply = adapter.parse_output(run_output(text="the answer"), 1.0)
        self.assertTrue(reply.ok)
        self.assertEqual(reply.text, "the answer")
        self.assertEqual(reply.meta["session_id"], "session-0d75cc6f")
        self.assertEqual(reply.meta["tokens_fresh_in"], 220)
        self.assertEqual(reply.meta["tokens_out"], 12)
        self.assertNotIn("tokens_cache_read", reply.meta)
        self.assertNotIn("tokens_cache_write", reply.meta)
        self.assertNotIn("tokens_reasoning", reply.meta)
        self.assertTrue({key for key in reply.meta if key.startswith("tokens_")}
                        <= set(type(adapter).TOKEN_KINDS))
        from swarmly.telegram import usage as us
        row = us.Entry.from_reply(alias="DeepSeek", started=1.0, ended=2.0,
                                  topic="general", reply=reply)
        self.assertEqual(row.tokens_in, 220)
        self.assertIsNone(row.tokens_cache_read)

    def test_a_failed_turn_says_why(self):
        adapter = self.adapter()
        out = run_output(kind="error")
        self.assertEqual(adapter.failure_summary(out, "dsh: TRANSPORT: x\n", 1),
                         "TRANSPORT: DeepSeek Messages transport failed")
        reply = adapter.parse_output(out, 1.0)
        self.assertFalse(reply.ok)
        self.assertIn("TRANSPORT", reply.error)
        # A stream cut off before its final event is not a reply.
        cut = "\n".join(run_output().splitlines()[:5])
        self.assertFalse(adapter.parse_output(cut, 1.0).ok)
        self.assertEqual(parse_events("not json\n")[0], [])

    def test_each_topic_keeps_its_session_and_a_lost_one_starts_again(self):
        calls = []
        outputs = [
            Done(run_output(session="session-aaaaaaaa", text="one")),
            Done(run_output(session="session-aaaaaaaa", text="two")),
            Done("", 'dsh: session "session-aaaaaaaa" does not exist; omit --session-id to '
                     "start a new Session\n", 1),
            Done(run_output(session="session-bbbbbbbb", text="three")),
        ]

        async def runner(argv, cwd, env, timeout):
            calls.append(list(argv))
            return outputs.pop(0)

        adapter = self.adapter(runner=runner)
        adapter.use_state_file(Path(self.tmp.name) / "dsh-sessions.json")

        def say(text):
            return asyncio.run(adapter.respond(IncomingMessage(
                text=text, author_alias="Efty", context_id="topic-7")))

        self.assertEqual(say("first").text, "one")
        self.assertNotIn("--session-id", calls[0])
        self.assertEqual(adapter.session_for("topic-7"), "session-aaaaaaaa")
        self.assertEqual(adapter.topic_mode("topic-7"), "session")
        self.assertEqual(say("second").text, "two")
        self.assertEqual(calls[1][calls[1].index("--session-id") + 1], "session-aaaaaaaa")
        self.assertEqual(say("third").text, "three")
        self.assertIn("--session-id", calls[2])
        self.assertNotIn("--session-id", calls[3])
        self.assertEqual(adapter.session_for("topic-7"), "session-bbbbbbbb")
        saved = json.loads((Path(self.tmp.name) / "dsh-sessions.json").read_text())
        self.assertEqual(saved["topic-7"]["session"], "session-bbbbbbbb")

    def test_a_topic_whose_folder_changed_starts_fresh_and_succeeds(self):
        calls = []
        outputs = [
            Done(run_output(session="session-aaaaaaaa", text="one")),
            Done(run_output(session="session-bbbbbbbb", text="two")),
        ]

        async def runner(argv, cwd, env, timeout):
            calls.append(list(argv))
            return outputs.pop(0)

        state = Path(self.tmp.name) / "dsh-sessions.json"
        one = Path(self.tmp.name) / "one"
        two = Path(self.tmp.name) / "two"
        one.mkdir()
        two.mkdir()
        message = IncomingMessage(text="hi", author_alias="Efty", context_id="topic-7")
        first = self.adapter(runner=runner, cwd=str(one))
        first.use_state_file(state)
        self.assertEqual(asyncio.run(first.respond(message)).text, "one")
        saved = json.loads(state.read_text(encoding="utf-8"))
        self.assertEqual(saved["topic-7"].get("cwd"), folder_key(one))

        second = self.adapter(runner=runner, cwd=str(two))
        second.use_state_file(state)
        self.assertEqual(second.topic_mode("topic-7"), "fresh")
        self.assertIsNone(second.session_for("topic-7"))
        reply = asyncio.run(second.respond(message))
        self.assertTrue(reply.ok)
        self.assertEqual(reply.text, "two")
        self.assertNotIn("--session-id", calls[1])
        self.assertEqual(second.session_for("topic-7"), "session-bbbbbbbb")
        saved = json.loads(state.read_text(encoding="utf-8"))
        self.assertEqual(saved["topic-7"]["cwd"], folder_key(two))

    def test_a_folder_change_on_the_same_adapter_starts_fresh_with_the_catchup_brief(self):
        calls = []
        outputs = [
            Done(run_output(session="session-aaaaaaaa", text="one")),
            Done(run_output(session="session-bbbbbbbb", text="two")),
        ]

        async def runner(argv, cwd, env, timeout):
            calls.append(list(argv))
            return outputs.pop(0)

        one = Path(self.tmp.name) / "one"
        two = Path(self.tmp.name) / "two"
        one.mkdir()
        two.mkdir()
        adapter = self.adapter(runner=runner, cwd=str(one))
        adapter.use_state_file(Path(self.tmp.name) / "dsh-sessions.json")
        asyncio.run(adapter.respond(IncomingMessage(
            text="first", author_alias="Efty", context_id="topic-7")))
        adapter.settings.cwd = str(two)
        reply = asyncio.run(adapter.respond(IncomingMessage(
            text="second", author_alias="Efty", context_id="topic-7",
            fresh_text="TASK: the original task\nsecond")))
        self.assertTrue(reply.ok)
        self.assertNotIn("--session-id", calls[1])
        self.assertIn("TASK: the original task", calls[1][-1])
        self.assertEqual(adapter.session_for("topic-7"), "session-bbbbbbbb")

    def test_a_session_recorded_in_another_folder_is_forgotten_and_retried_fresh(self):
        calls = []
        outputs = [
            Done(run_output(session="session-aaaaaaaa", text="one")),
            Done("", 'dsh: session "session-aaaaaaaa" was recorded in "/one", not "/two"\n', 1),
            Done(run_output(session="session-bbbbbbbb", text="fresh")),
        ]

        async def runner(argv, cwd, env, timeout):
            calls.append(list(argv))
            return outputs.pop(0)

        adapter = self.adapter(runner=runner)
        adapter.use_state_file(Path(self.tmp.name) / "dsh-sessions.json")

        def say(text, **extra):
            return asyncio.run(adapter.respond(IncomingMessage(
                text=text, author_alias="Efty", context_id="topic-7", **extra)))

        self.assertEqual(say("first").text, "one")
        reply = say("second", fresh_text="TASK: original task\nsecond")
        self.assertTrue(reply.ok)
        self.assertEqual(reply.text, "fresh")
        self.assertIn("--session-id", calls[1])
        self.assertEqual(calls[1][calls[1].index("--session-id") + 1], "session-aaaaaaaa")
        self.assertNotIn("--session-id", calls[2])
        self.assertIn("TASK: original task", calls[2][-1])
        self.assertEqual(adapter.session_for("topic-7"), "session-bbbbbbbb")

    def test_a_folder_mismatch_is_not_retried_more_than_once(self):
        calls = []
        mismatch = 'dsh: session "session-{}" was recorded in "/x", not "/y"\n'
        outputs = [
            Done(run_output(session="session-aaaaaaaa", text="one")),
            Done("", mismatch.format("aaaaaaaa"), 1),
            Done("", mismatch.format("aaaaaaaa"), 1),
        ]

        async def runner(argv, cwd, env, timeout):
            calls.append(list(argv))
            return outputs.pop(0)

        adapter = self.adapter(runner=runner)
        adapter.use_state_file(Path(self.tmp.name) / "dsh-sessions.json")

        def say(text):
            return asyncio.run(adapter.respond(IncomingMessage(
                text=text, author_alias="Efty", context_id="topic-7")))

        say("first")
        reply = say("second")
        self.assertFalse(reply.ok)
        self.assertEqual(len(calls), 3)
        self.assertNotIn("--session-id", calls[2])
        self.assertIsNone(adapter.session_for("topic-7"))

    def test_a_wrong_folder_refusal_quoted_on_stdout_does_not_reset_the_session(self):
        calls = []
        outputs = [
            Done(run_output(session="session-aaaaaaaa", text="one")),
            Done('assistant says: session "session-aaaaaaaa" was recorded in "/x", '
                 'not "/y"\n', "", 1),
            Done(run_output(session="session-bbbbbbbb", text="fresh")),
        ]

        async def runner(argv, cwd, env, timeout):
            calls.append(list(argv))
            return outputs.pop(0)

        adapter = self.adapter(runner=runner)
        adapter.use_state_file(Path(self.tmp.name) / "dsh-sessions.json")

        def say(text):
            return asyncio.run(adapter.respond(IncomingMessage(
                text=text, author_alias="Efty", context_id="topic-7")))

        self.assertEqual(say("first").text, "one")
        reply = say("second")
        self.assertFalse(reply.ok)
        self.assertEqual(len(calls), 2, "stdout text triggered a fresh-session retry")
        self.assertEqual(calls[1][calls[1].index("--session-id") + 1], "session-aaaaaaaa")
        self.assertEqual(adapter.session_for("topic-7"), "session-aaaaaaaa")

    def test_a_custom_command_is_left_alone(self):
        adapter = self.adapter(command="my-wrapper --model x {prompt}")
        self.assertEqual(adapter.build_argv("hi"), ["my-wrapper", "--model", "x", "hi"])
        self.assertFalse(adapter._sessions_supported())

    def test_transcripts_are_the_plain_text_store(self):
        adapter = self.adapter()
        self.assertEqual(adapter.transcript_roots(), [self.home / "swarmly-sessions"])
        env = adapter.environment({"PATH": "/bin"})
        self.assertEqual(env["DSH_TELEMETRY_DISABLED"], "1")
        adapter.settings.extra_env["DSH_TELEMETRY_DISABLED"] = ""
        self.assertEqual(adapter.environment({"PATH": "/bin"})["DSH_TELEMETRY_DISABLED"], "")

    def test_in_the_sandbox_the_patch_and_transcripts_are_in_its_home(self):
        written = {}

        class Box:
            def write_home_file(self, folder, name, text):
                written[(folder, name)] = text
                return f"/home/agent/{folder}/{name}"

            def home_path(self, *parts):
                return Path("/host/sandbox").joinpath(*parts)

        adapter = self.adapter()
        adapter.sandbox = Box()
        argv = adapter.build_argv("hi")
        self.assertTrue(argv[argv.index("--patch") + 1].startswith("/home/agent/.dsh/swarmly/"))
        self.assertEqual([folder for folder, _ in written], [".dsh/swarmly"])
        self.assertEqual(adapter.transcript_roots(),
                         [Path("/host/sandbox/.dsh/swarmly-sessions")])

    @unittest.skipIf(os.name == "nt", "the host wrapper is POSIX only")
    def test_the_github_token_survives_dshs_shell_scrub_on_the_host(self):
        import subprocess
        bin_dir = Path(self.tmp.name) / "bin"
        bin_dir.mkdir()
        fake = bin_dir / "gh"
        fake.write_text('#!/bin/sh\necho "token=${GH_TOKEN:-none} args=$*"\n')
        fake.chmod(0o755)
        adapter = self.adapter()
        adapter.github_token_env = "GH_TOKEN_UNIT"
        env = adapter.environment({"PATH": f"{bin_dir}:/bin:/usr/bin", "GH_TOKEN_UNIT": "tok123"})
        self.assertEqual(env["GH_TOKEN"], "tok123")
        self.assertEqual(env["SWARMLY_GH_AUTH"], "tok123")
        wrapper_dir = self.home / "swarmly" / "bin"
        self.assertTrue(env["PATH"].startswith(str(wrapper_dir) + os.pathsep))
        # What dsh's bash child sees: every *TOKEN* name gone.
        scrubbed = {k: v for k, v in env.items()
                    if not any(w in k.upper() for w in ("KEY", "PASSWORD", "SECRET", "TOKEN"))}
        out = subprocess.run(["gh", "api", "user"], env=scrubbed, capture_output=True,
                             text=True, check=True).stdout
        self.assertEqual(out.strip(), "token=tok123 args=api user")
        # A second run neither rewrites the wrapper into itself nor stacks PATH entries.
        adapter.environment({"PATH": env["PATH"], "GH_TOKEN_UNIT": "tok123"})
        self.assertIn(str(fake), (wrapper_dir / "gh").read_text())

    @unittest.skipIf(os.name == "nt", "the host wrapper is POSIX only")
    def test_a_path_that_already_starts_with_the_wrapper_still_gets_the_token(self):
        bin_dir = Path(self.tmp.name) / "bin"
        bin_dir.mkdir()
        (bin_dir / "gh").write_text("#!/bin/sh\n")
        (bin_dir / "gh").chmod(0o755)
        adapter = self.adapter()
        adapter.github_token_env = "GH_TOKEN_UNIT"
        first = adapter.environment({"PATH": str(bin_dir), "GH_TOKEN_UNIT": "tok"})
        again = adapter.environment({"PATH": first["PATH"], "GH_TOKEN_UNIT": "tok"})
        self.assertEqual(again["SWARMLY_GH_AUTH"], "tok")
        self.assertEqual(again["PATH"], first["PATH"])        # one entry, not two
        wrapper = (self.home / "swarmly" / "bin" / "gh").read_text()
        self.assertIn(f"exec {bin_dir / 'gh'}", wrapper)
        self.assertNotIn("\r", wrapper)

    @unittest.skipIf(os.name == "nt", "the host wrapper is POSIX only")
    def test_with_the_role_guard_the_two_wrappers_never_exec_each_other(self):
        import subprocess
        bin_dir = Path(self.tmp.name) / "bin"
        bin_dir.mkdir()
        fake = bin_dir / "gh"
        fake.write_text('#!/bin/sh\necho "real token=${GH_TOKEN:-none}"\n')
        fake.chmod(0o755)
        adapter = self.adapter()
        adapter.github_token_env = "GH_TOKEN_UNIT"
        adapter.role_name = "developer"
        adapter.guard_dir = Path(self.tmp.name) / "guard"
        base = {"PATH": f"{bin_dir}:/bin:/usr/bin", "GH_TOKEN_UNIT": "tok123",
                "HOME": self.tmp.name}
        first = adapter.environment(base)
        # A transport started from a shell whose PATH already holds both wrappers.
        again = adapter.environment({**base, "PATH": first["PATH"]})
        scrubbed = {k: v for k, v in again.items()
                    if not any(w in k.upper() for w in ("KEY", "PASSWORD", "SECRET", "TOKEN"))}
        out = subprocess.run(["gh", "api", "user"], env=scrubbed, capture_output=True,
                             text=True, timeout=30)
        self.assertEqual(out.stdout.strip(), "real token=tok123", out.stderr)

    @unittest.skipIf(os.name == "nt", "the host wrapper is POSIX only")
    def test_the_role_guards_git_settings_survive_dshs_scrub(self):
        import shutil
        import subprocess
        if not shutil.which("git"):
            self.skipTest("no git")
        repo = Path(self.tmp.name) / "repo"
        subprocess.run(["git", "init", "-q", str(repo)], check=True, env=git_env())
        adapter = self.adapter()
        adapter.role_name = "developer"
        adapter.guard_dir = Path(self.tmp.name) / "guard"
        base = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": self.tmp.name}
        env = adapter.environment(base)
        self.assertNotIn("GIT_CONFIG_COUNT", env)
        self.assertEqual(env["SWARMLY_GIT_CFG_COUNT"], "1")
        self.assertEqual(env["SWARMLY_GIT_CFG_NAME_0"], "core.hooksPath")

        def scrub(values):
            return {k: v for k, v in values.items()
                    if not any(w in k.upper() for w in ("KEY", "PASSWORD", "SECRET", "TOKEN"))}

        hooks = str(adapter.guard_dir / "hooks")
        out = subprocess.run(["git", "-C", str(repo), "config", "core.hooksPath"],
                             env=git_env(scrub(env)), capture_output=True, text=True)
        self.assertEqual((out.returncode, out.stdout.strip()), (0, hooks), out.stderr)
        # What the guard's pass-through hooks do: GIT_CONFIG_COUNT=0 reads the repository's
        # own settings, so the wrapper must not put the override back.
        out = subprocess.run(["git", "-C", str(repo), "config", "core.hooksPath"],
                             env=git_env(scrub(env), GIT_CONFIG_COUNT="0"),
                             capture_output=True, text=True)
        self.assertEqual(out.stdout.strip(), "")
        # Without the adapter's move, the scrub leaves GIT_CONFIG_COUNT alone: git refuses.
        # (GIT_CONFIG_KEY_0 is gone, GIT_CONFIG_VALUE_0 and GIT_CONFIG_COUNT stay.)
        plain = git_env(scrub(base), GIT_CONFIG_COUNT="1", GIT_CONFIG_VALUE_0=hooks)
        self.assertEqual(subprocess.run(["git", "-C", str(repo), "status"], env=plain,
                                        capture_output=True).returncode, 128)

    def test_in_the_sandbox_git_settings_are_left_alone(self):
        adapter = self.adapter()
        adapter.sandbox = object()
        env = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "a.b", "GIT_CONFIG_VALUE_0": "c"}
        with mock.patch.object(type(adapter), "_carry_git_config") as carry:
            with mock.patch("swarmly.telegram.adapters.base.SubprocessAdapter.environment",
                            return_value=dict(env)):
                adapter.environment({})
        carry.assert_not_called()

    def test_a_copy_inherited_from_the_host_never_reaches_a_runtime(self):
        from swarmly.telegram.adapters.base import is_secret_env
        self.assertTrue(is_secret_env("SWARMLY_GH_AUTH"))
        env = self.adapter().environment({"PATH": "/bin", "SWARMLY_GH_AUTH": "stale"})
        self.assertNotIn("SWARMLY_GH_AUTH", env)

    def test_the_sandbox_writes_home_files_with_unix_line_ends(self):
        from types import SimpleNamespace
        from swarmly.telegram.sandbox import DockerSandbox
        home = Path(self.tmp.name) / "box"
        home.mkdir()
        fake = SimpleNamespace(host_home=home)
        DockerSandbox.write_home_file(fake, ".local/bin", "gh", "#!/bin/sh\nexec gh\n")
        self.assertEqual((home / ".local" / "bin" / "gh").read_bytes(), b"#!/bin/sh\nexec gh\n")

    def test_no_github_token_means_no_wrapper_and_no_copy(self):
        env = self.adapter().environment({"PATH": "/bin"})
        self.assertNotIn("SWARMLY_GH_AUTH", env)
        self.assertFalse((self.home / "swarmly" / "bin").exists())

    def test_in_the_sandbox_the_gh_wrapper_goes_first_on_the_images_path(self):
        host_home = Path(self.tmp.name) / "box-home"
        host_home.mkdir()

        class Box:
            def write_home_file(self, folder, name, text):
                target = host_home / folder / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(text)
                return f"/home/agent/{folder}/{name}"

            def home_path(self, *parts):
                return host_home.joinpath(*parts)

        adapter = self.adapter()
        adapter.sandbox = Box()
        adapter.github_token_env = "GH_TOKEN_UNIT"
        env = adapter.environment({"PATH": "/bin", "GH_TOKEN_UNIT": "tok123"})
        self.assertEqual(env["SWARMLY_GH_AUTH"], "tok123")
        self.assertEqual(env["PATH"], "/bin")           # the image's own PATH applies inside
        wrapper = host_home / ".local" / "bin" / "gh"
        self.assertIn("exec /usr/bin/gh", wrapper.read_text())
        if os.name != "nt":
            self.assertTrue(os.access(wrapper, os.X_OK))
        from swarmly.telegram.sandbox import RUN_ENV
        self.assertIn("SWARMLY_GH_AUTH", RUN_ENV)

    def test_an_empty_run_names_the_node_version(self):
        async def runner(argv, cwd, env, timeout):
            return Done("", "", 0)              # dsh on Node 22.16: nothing, exit 0

        reply = asyncio.run(self.adapter(runner=runner).respond(
            IncomingMessage(text="hi", author_alias="a")))
        self.assertFalse(reply.ok)
        self.assertIn("node --version", reply.error)

    def test_a_long_prompt_moves_to_stdin(self):
        adapter = self.adapter()
        prompt = "x" * 30_000
        argv, stdin = adapter.prompt_off_argv(adapter.build_argv(prompt), prompt)
        self.assertEqual(stdin, prompt)
        self.assertNotIn(prompt, argv)
        self.assertNotEqual(argv[-1], "--")


if __name__ == "__main__":
    unittest.main()
