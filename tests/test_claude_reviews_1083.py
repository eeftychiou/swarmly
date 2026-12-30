"""Claude reviews through the pr-reviewer subagent, with code-enforced limits (#1083).

Cover the slice-1 acceptance cases that can be tested in code: the off-by-default setting
and its reviewer model/effort, the ``--agents`` definitions and hook limits (host and
sandbox), the longer review turn timeout and reviewer usage, one review per green head with
one retry then a hand-off, and the merge gate refusing Claude's verdict on a PR Claude
wrote even when the commit author is ``Claude`` and the alias ``Claudebot``.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from swarmly.github.client import PRChecks
from swarmly.github.watch import GitHubWatcher
from swarmly.telegram import merge_gate as mg
from swarmly.telegram.adapters.base import AdapterReply, IncomingMessage
from swarmly.telegram.adapters.claude import ClaudeAdapter
from swarmly.telegram.commands import is_command_reply
from swarmly.telegram.config import AdapterSettings, AgentConfig, ConfigError
from tests.test_telegram_channel import (ADMIN_ID, GROUP, event, make_channel,
                                         make_config, run)

REPO = "example-org/webapp"
TOPIC = 12
HEAD = "aaaaaaa1111111111111111111111111111111111"
HEAD2 = "bbbbbbb2222222222222222222222222222222222"


def fake_runner(reply_text="short review result", argv_sink=None, timeout_sink=None,
                env_sink=None, returncode=0):
    calls = []

    async def runner(argv, cwd, env, timeout):
        calls.append(list(argv))
        if argv_sink is not None:
            argv_sink.append(list(argv))
        if timeout_sink is not None:
            timeout_sink.append(timeout)
        if env_sink is not None:
            env_sink.append(dict(env))
        payload = {"type": "result", "subtype": "success", "is_error": False,
                   "result": reply_text, "session_id": "s-1", "total_cost_usd": 0.02,
                   "num_turns": 1,
                   "usage": {"input_tokens": 10, "output_tokens": 5}}
        process = SimpleNamespace(returncode=returncode)
        out = json.dumps(payload).encode()
        err = b""

        class Comm:
            async def communicate(self):
                return out, err

        return _Proc(process.returncode, out, err)

    return runner, calls


class _Proc:
    def __init__(self, returncode, out, err):
        self.returncode = returncode
        self._out = out
        self._err = err
        self.stdout = None
        self.stderr = None

    async def communicate(self):
        return self._out, self._err

    async def wait(self):
        return self.returncode


def claude_adapter(tmp, *, runner=None, **settings_attrs):
    settings = AdapterSettings(type="claude", cwd=tmp)
    for key, value in settings_attrs.items():
        setattr(settings, key, value)
    adapter = ClaudeAdapter("Claudebot", settings, runner=runner)
    adapter.reviewer_role_text = "YOUR REVIEWER ROLE TEXT"
    return adapter


def incoming(text="review #20", **kw):
    return IncomingMessage(text=text, author_alias="Claudebot", **kw)


class TestReviewSettings(unittest.TestCase):
    def test_defaults_off_and_config_parses_reviewer_settings(self):
        cfg = make_config(adapter={"type": "claude_thread"})
        self.assertEqual(getattr(cfg.adapter, "claude_reviews", "MISSING"), False)
        cfg = make_config(adapter={"type": "claude_thread", "claude_reviews": True,
                                   "review_model": "opus", "review_effort": "high",
                                   "review_timeout_seconds": 2400})
        self.assertTrue(cfg.adapter.claude_reviews)
        self.assertEqual(cfg.adapter.review_model, "opus")
        self.assertEqual(cfg.adapter.review_effort, "high")
        self.assertEqual(cfg.adapter.review_timeout_seconds, 2400)
        from swarmly.telegram.claude_reviews import effective
        self.assertEqual(effective(cfg).timeout_seconds, 2400.0)

    def test_bad_reviewer_settings_are_refused(self):
        with self.assertRaises(ConfigError):
            AgentConfig.from_dict({
                "agent": {"name": "B", "alias": "B", "bot_token": "1:T",
                          "home_channel_id": GROUP, "admin_user_id": 1},
                "adapter": {"type": "claude", "review_effort": "huge"}})
        with self.assertRaises(ConfigError):
            AgentConfig.from_dict({
                "agent": {"name": "B", "alias": "B", "bot_token": "1:T",
                          "home_channel_id": GROUP, "admin_user_id": 1},
                "adapter": {"type": "claude", "review_model": "-bad flag"}})
        with self.assertRaises(ConfigError):
            AgentConfig.from_dict({
                "agent": {"name": "B", "alias": "B", "bot_token": "1:T",
                          "home_channel_id": GROUP, "admin_user_id": 1},
                "adapter": {"type": "claude", "review_timeout_seconds": 0}})

    def test_claude_reviews_command_sets_model_effort_and_resets(self):
        channel = make_channel(make_config(adapter={"type": "claude"}))
        sent = []

        def say(text, **kw):
            kw.setdefault("author_id", ADMIN_ID)
            kw.setdefault("username", "alice")
            kw.setdefault("is_bot", False)
            before = len(channel._test_sender.sent)
            run(channel.handle_event(event(text, **kw)))
            new = [str(row.get("text", "")) for row in channel._test_sender.sent[before:]]
            joined = "\n".join(new)
            sent.append(joined)
            return joined

        self.assertIn("claude_reviews=off", say("/claude_reviews@HermesBot"))
        self.assertIn("claude reviews on", say("/claude_reviews@HermesBot on", message_id=2))
        self.assertTrue(channel.claude_review_settings().enabled)
        self.assertTrue(any(is_command_reply(row) for row in sent))
        self.assertTrue(channel.adapter.review_settings.enabled)
        say("/claude_reviews@HermesBot model opus", message_id=3)
        say("/claude_reviews@HermesBot effort high", message_id=4)
        say("/claude_reviews@HermesBot timeout 2400", message_id=41)
        settings = channel.claude_review_settings()
        self.assertEqual((settings.model, settings.effort), ("opus", "high"))
        self.assertEqual(channel._review_timeout_seconds(), 2400.0)
        report = say("/claude_reviews@HermesBot", message_id=5)
        self.assertIn("review model=opus", report)
        self.assertIn("review effort=high", report)
        self.assertIn("review timeout=2400s", report)
        say("/claude_reviews@HermesBot timeout default", message_id=51)
        self.assertEqual(channel._review_timeout_seconds(), 1800.0)
        say("/claude_reviews@HermesBot default", message_id=6)
        self.assertFalse(channel.claude_review_settings().enabled)
        # Non-admin refused, invalid values refused and changed nothing.
        refused = say("/claude_reviews@HermesBot on", author_id=202,
                      username="CodexBot", is_bot=True, message_id=7)
        self.assertIn("only the admin", refused)
        self.assertFalse(channel.claude_review_settings().enabled)
        say("/claude_reviews@HermesBot effort nope", message_id=8)
        self.assertEqual(channel.claude_review_settings().effort, "high")

    def test_default_returns_to_a_config_true_default(self):
        channel = make_channel(make_config(adapter={"type": "claude",
                                                    "claude_reviews": True}))
        self.assertTrue(channel.claude_review_settings().enabled)
        run(channel.handle_event(event("/claude_reviews@HermesBot off", author_id=ADMIN_ID,
                                       username="alice", is_bot=False)))
        self.assertFalse(channel.claude_review_settings().enabled)
        before = len(channel._test_sender.sent)
        run(channel.handle_event(event("/claude_reviews@HermesBot default", author_id=ADMIN_ID,
                                       username="alice", is_bot=False, message_id=2)))
        self.assertTrue(channel.claude_review_settings().enabled)
        self.assertIn("claude reviews on",
                      " ".join(str(r.get("text", "")) for r in channel._test_sender.sent[before:]))

    def test_non_claude_adapter_is_refused_and_unchanged(self):
        channel = make_channel(make_config(adapter={"type": "echo"}))
        run(channel.handle_event(event("/claude_reviews@HermesBot on", author_id=ADMIN_ID,
                                       username="alice", is_bot=False)))
        self.assertIn("need a Claude adapter", channel._test_sender.last)

    def test_setting_survives_a_restart_and_defaults_come_from_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_config(adapter={"type": "claude"}, bus={"repo": tmp})
            cfg.source_path = Path(tmp) / "config.yaml"
            channel = make_channel(cfg)
            run(channel.handle_event(event("/claude_reviews@HermesBot on", author_id=ADMIN_ID,
                                           username="alice", is_bot=False)))
            again = make_channel(cfg)
            self.assertTrue(again.claude_review_settings().enabled)
            self.assertEqual(again.claude_review_settings().enabled_source,
                             "/claude_reviews")
            run(again.handle_event(event("/claude_reviews@HermesBot default", author_id=ADMIN_ID,
                                         username="alice", is_bot=False, message_id=2)))
            self.assertFalse(again.claude_review_settings().enabled)

    def test_dashboard_controls_and_form_carry_the_setting(self):
        from swarmly.telegram import control as control_mod
        channel = make_channel(make_config(adapter={"type": "claude"}))
        for action in ("bot.claude_reviews", "bot.review_model", "bot.review_effort"):
            self.assertIn(action, channel.control_actions())
            self.assertIsNotNone(control_mod.control(action))
        run(channel._apply_pick("bot.claude_reviews", "on"))
        self.assertTrue(channel.claude_review_settings().enabled)
        said = run(channel._apply_settings("", "claude_reviews=on;review_model=opus;"
                                               "review_effort=high"))
        self.assertIn("claude_reviews", said)
        fields = {row["key"]: row for row in channel.settings_fields()}
        self.assertEqual(fields["review_model"]["value"], "opus")
        self.assertEqual(fields["review_effort"]["value"], "high")
        self.assertIn("claude_reviews", channel.control_report("bot.claude_reviews"))
        self.assertIn("review_timeout_seconds",
                      {row["key"] for row in channel.settings_fields()})


class TestReviewerAgents(unittest.TestCase):
    def test_off_keeps_the_command_and_on_passes_the_agent_definitions(self):
        with tempfile.TemporaryDirectory() as tmp:
            off_envs = []
            off, off_calls = fake_runner(env_sink=off_envs)
            adapter = claude_adapter(tmp, runner=off)
            adapter.review_settings = SimpleNamespace(enabled=False, model="", effort="")
            asyncio.run(adapter.respond(incoming()))
            self.assertNotIn("--agents", off_calls[0])
            self.assertNotIn("CLAUDE_CODE_FORK_SUBAGENT", off_envs[0])

            runner, calls = fake_runner()
            adapter = claude_adapter(tmp, runner=runner)
            adapter.review_settings = SimpleNamespace(enabled=True, model="", effort="")
            asyncio.run(adapter.respond(incoming()))
            argv = calls[0]
            self.assertIn("--agents", argv)
            payload = json.loads(Path(argv[argv.index("--agents") + 1]).read_text())
            self.assertIn("pr-reviewer", payload)
            self.assertIn("design-reviewer", payload)
            pr = payload["pr-reviewer"]
            self.assertIn("YOUR REVIEWER ROLE TEXT", pr["prompt"])
            self.assertIn("— Claudebot", pr["prompt"])
            self.assertEqual(pr["model"], "inherit")
            self.assertNotIn("effort", pr)
            self.assertNotIn("Edit", pr["tools"])
            self.assertIn("Bash", pr["tools"])
            self.assertEqual(pr["isolation"], "worktree")
            self.assertIn("PreToolUse", pr["hooks"])
            self.assertIn("design-reviewer", payload)

    def test_reviewer_model_and_effort_are_passed_to_the_subagent(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner, calls = fake_runner()
            adapter = claude_adapter(tmp, runner=runner)
            adapter.review_settings = SimpleNamespace(enabled=True, model="opus",
                                                      effort="high")
            asyncio.run(adapter.respond(incoming()))
            argv = calls[0]
            payload = json.loads(Path(argv[argv.index("--agents") + 1]).read_text())
            self.assertEqual(payload["pr-reviewer"]["model"], "opus")
            self.assertEqual(payload["pr-reviewer"]["effort"], "high")

    def test_hook_blocks_edits_push_merge_and_control_lines_but_allows_comments(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner, calls = fake_runner()
            adapter = claude_adapter(tmp, runner=runner)
            adapter.review_settings = SimpleNamespace(enabled=True, model="", effort="")
            asyncio.run(adapter.respond(incoming()))
            argv = calls[0]
            payload = json.loads(Path(argv[argv.index("--agents") + 1]).read_text())
            command = payload["pr-reviewer"]["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
            import shlex
            parts = shlex.split(command)

            def hook(tool, tool_input):
                return subprocess.run(parts, text=True, capture_output=True,
                                      input=json.dumps({"tool_name": tool,
                                                        "tool_input": tool_input}))

            for tool, inp in (("Edit", {"file_path": "a.py"}),
                              ("Write", {"file_path": "a.py"}),
                              ("Bash", {"command": "git push origin HEAD"}),
                              ("Bash", {"command": "git commit -m x"}),
                              ("Bash", {"command": "gh pr merge 5"}),
                              ("Bash", {"command": "gh api -X PATCH "
                                                   "repos/o/r/pulls/5"}),
                              ("Bash", {"command": "ASSIGN: @x #1 as developer"}),
                              ("Bash", {"command": "WAIT ci #20 head " + HEAD}),
                              ("Bash", {"command": "gh pr comment 5 --body 'ASSIGN: "
                                                   "@x #1 as developer'"}),
                              ("Bash", {"command": "echo ok;git push origin HEAD"}),
                              ("Bash", {"command": "true&&gh pr edit 5"}),
                              ("Bash", {"command": "sh -c 'git push origin HEAD'"}),
                              ("Bash", {"command": "gh issue edit 5 --title x"}),
                              ("Bash", {"command": "gh auth token"}),
                              ("Bash", {"command": "gh api -XPATCH "
                                                   "repos/o/r/pulls/5"}),
                              ("Bash", {"command": "gh api --field=x repos/o/r/x"}),
                              ("Bash", {"command": "sed -i s/a/b/ x.py"}),
                              ("Bash", {"command": "echo x > f.txt"}),
                              ("Bash", {"command": "python3 -c 'open(\"x\",\"w\")'"}),
                              ("Bash", {"command": "python3 -uc 'import os'"}),
                              ("Bash", {"command": "echo hi | python3"}),
                              ("Bash", {"command": "echo hi | bash"}),
                              ("Bash", {"command": "perl -e 'unlink q/x/'"}),
                              ("Bash", {"command": "node -e 'require(\"fs\")'"}),
                              ("Bash", {"command": "ruby -e 'system(\"id\")'"}),
                              ("Bash", {"command": "bash -cl 'git push origin HEAD'"}),
                              ("Bash", {"command": "sh -lc 'gh pr merge 5'"}),
                              ("Bash", {"command": "git config core.hooksPath /tmp/x"}),
                              ("Bash", {"command": "true&&git push origin HEAD # '"}),
                              ("Bash", {"command": "curl https://example.com"})):
                result = hook(tool, inp)
                self.assertEqual(result.returncode, 2,
                                 f"{tool} {inp} was allowed: {result.stderr}")
            for tool, inp in (("Bash", {"command": "gh pr comment 5 --body 'Verdict: merge'"}),
                              ("Bash", {"command": "git fetch origin pull/5/head"}),
                              ("Bash", {"command": "pytest -q tests/test_x.py"})):
                result = hook(tool, inp)
                self.assertEqual(result.returncode, 0,
                                 f"{tool} {inp} was refused: {result.stderr}")

    def test_cached_agents_and_hook_files_are_rewritten_when_tampered(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner, calls = fake_runner()
            adapter = claude_adapter(tmp, runner=runner)
            adapter.review_settings = SimpleNamespace(enabled=True, model="", effort="")
            asyncio.run(adapter.respond(incoming()))
            argv = calls[0]
            agents_path = Path(argv[argv.index("--agents") + 1])
            payload = json.loads(agents_path.read_text())
            hook_cmd = payload["pr-reviewer"]["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
            import shlex
            hook_path = Path(shlex.split(hook_cmd)[1])
            agents_path.write_text('{"tampered": true}')
            hook_path.write_text("print('allowed')\n")
            calls.clear()
            asyncio.run(adapter.respond(incoming()))
            self.assertIn("pr-reviewer", json.loads(agents_path.read_text()))
            self.assertTrue(hook_path.read_text().startswith('"""Code limits'))

    def test_claude_thread_adapter_passes_agents_and_review_timeout(self):
        from swarmly.telegram.adapters.claude import ClaudeThreadAdapter
        with tempfile.TemporaryDirectory() as tmp:
            runner, calls = fake_runner()
            settings = AdapterSettings(type="claude_thread", cwd=tmp)
            adapter = ClaudeThreadAdapter("Claudebot", settings, runner=runner)
            adapter.reviewer_role_text = "YOUR REVIEWER ROLE TEXT"
            adapter.review_settings = SimpleNamespace(enabled=True, model="", effort="")
            asyncio.run(adapter.respond(incoming("review", review=True,
                                                 timeout_seconds=2200)))
            argv = calls[0]
            self.assertIn("--agents", argv)
            self.assertIn("--resume" if "--resume" in argv else "--session-id", argv)

    @unittest.skipIf(os.name == "nt", "symlinks need a privilege on Windows")
    def test_cached_hook_write_replaces_a_symlink_without_following_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner, calls = fake_runner()
            adapter = claude_adapter(tmp, runner=runner)
            adapter.review_settings = SimpleNamespace(enabled=True, model="", effort="")
            asyncio.run(adapter.respond(incoming()))
            argv = calls[0]
            payload = json.loads(Path(argv[argv.index("--agents") + 1]).read_text())
            hook_cmd = payload["pr-reviewer"]["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
            import shlex
            hook_path = Path(shlex.split(hook_cmd)[1])
            victim = Path(tmp) / "victim.txt"
            victim.write_text("untouched")
            hook_path.unlink()
            hook_path.symlink_to(victim)
            calls.clear()
            asyncio.run(adapter.respond(incoming()))
            self.assertEqual(victim.read_text(), "untouched")
            self.assertFalse(hook_path.is_symlink())
            self.assertTrue(hook_path.read_text().startswith('"""Code limits'))

    def test_sandbox_paths_are_written_into_the_sandbox_home(self):
        with tempfile.TemporaryDirectory() as tmp:
            written = {}

            class FakeSandbox:
                def write_home_file(self, folder, name, text):
                    key = f"{folder}/{name}"
                    written[key] = text
                    return "/home/agent/" + key

            runner, calls = fake_runner()
            adapter = claude_adapter(tmp, runner=runner)
            adapter.sandbox = FakeSandbox()
            adapter.review_settings = SimpleNamespace(enabled=True, model="", effort="")
            asyncio.run(adapter.respond(incoming()))
            argv = calls[0]
            agents_path = argv[argv.index("--agents") + 1]
            self.assertTrue(agents_path.startswith("/home/agent/.swarmly-agents/"))
            payload = json.loads(
                next(text for name, text in written.items()
                     if name.startswith(".swarmly-agents/")))
            command = payload["pr-reviewer"]["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
            self.assertIn("python3 /home/agent/.swarmly-review/limits.py", command)
            self.assertIn(".swarmly-review/limits.py", written)

    def test_review_turn_gets_its_own_longer_timeout_and_guard_role(self):
        with tempfile.TemporaryDirectory() as tmp:
            timeouts = []
            envs = []
            runner, calls = fake_runner(timeout_sink=timeouts, env_sink=envs)
            adapter = claude_adapter(tmp, runner=runner, timeout_seconds=900,
                                     review_timeout_seconds=2400)
            adapter.role_name = "coordinator"
            adapter.guard_dir = Path(tmp) / "guard"
            bin_dir = Path(tmp) / "bin"
            bin_dir.mkdir()
            for name in ("gh", "git"):
                path = bin_dir / name
                path.write_text("#!/bin/sh\nexit 0\n")
                path.chmod(0o755)
            adapter.review_settings = SimpleNamespace(enabled=True, model="", effort="")
            with patch.dict(os.environ, {"PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"}):
                asyncio.run(adapter.respond(incoming("normal")))
                asyncio.run(adapter.respond(incoming("review", review=True,
                                                     timeout_seconds=2400)))
            self.assertEqual(timeouts, [900.0, 2400.0])
            self.assertEqual(envs[0].get("SWARMLY_ROLE"), "coordinator")
            self.assertEqual(envs[1].get("SWARMLY_ROLE"), "reviewer")
            self.assertEqual(envs[0].get("CLAUDE_CODE_FORK_SUBAGENT"), "0")

    def test_review_usage_counts_subagent_model_usage(self):
        payload = {"result": "done", "subtype": "success", "total_cost_usd": 0.42,
                   "usage": {"input_tokens": 10, "output_tokens": 5},
                   "modelUsage": {
                       "opus": {"inputTokens": 100, "outputTokens": 20,
                                "cacheReadInputTokens": 50,
                                "cacheCreationInputTokens": 10},
                       "haiku": {"inputTokens": 30, "outputTokens": 2}}}

        async def runner(argv, cwd, env, timeout):
            return _Proc(0, json.dumps(payload).encode(), b"")

        with tempfile.TemporaryDirectory() as tmp:
            adapter = claude_adapter(tmp, runner=runner)
            reply = asyncio.run(adapter.respond(incoming("review", review=True)))
        self.assertTrue(reply.meta.get("review"))
        self.assertEqual(reply.meta["tokens_fresh_in"], 130)
        self.assertEqual(reply.meta["tokens_cache_read"], 50)
        self.assertEqual(reply.meta["tokens_cache_write"], 10)
        self.assertEqual(reply.meta["tokens_out"], 22)
        self.assertEqual(reply.meta["total_cost_usd"], 0.42)
        # A normal turn keeps reading the top-level usage, not modelUsage.
        with tempfile.TemporaryDirectory() as tmp:
            adapter = claude_adapter(tmp, runner=runner)
            reply = asyncio.run(adapter.respond(incoming("hello")))
        self.assertNotIn("review", reply.meta)
        self.assertEqual((reply.meta["tokens_fresh_in"], reply.meta["tokens_out"]),
                         (10, 5))


class ReviewGitHub:
    """A GitHub client whose PR view can receive a posted verdict from the fake reviewer."""

    def __init__(self):
        self.checks = []
        self.calls = []
        self.view = SimpleNamespace(body="Closes #7\n\nApproved design.", comments=[],
                                    reviews=[])
        self.post_verdict = True

    def notifications(self, repo=None):
        return []

    def issues_with_label(self, repo, label):
        return []

    def ref_kind_state(self, repo, number):
        return ("open", True)

    def pr_checks(self, repo, number):
        self.calls.append((repo, number))
        return self.checks.pop(0) if self.checks else None

    def pr_view(self, repo, number):
        return self.view


class ReviewAdapter:
    def __init__(self, client, *, ok=True):
        self.client = client
        self.ok = ok
        self.received = []
        self.scripted = []

    async def respond(self, message):
        self.received.append(message)
        client = self.client
        if self.scripted:
            action = self.scripted.pop(0)
            if action == "verdict":
                self._post(message)
            elif action == "error":
                return AdapterReply(ok=False, error="review failed")
            return AdapterReply(ok=True, text="short result")
        if message.review and self.ok and client.post_verdict:
            self._post(message)
        return AdapterReply(ok=True, text="short result")

    def _post(self, message):
        import re
        match = re.search(r"head ([0-9a-f]{40})", message.text or "")
        head = match.group(1) if match else HEAD
        self.client.view.comments.append(SimpleNamespace(
            body=f"Head {head[:7]}: no blockers\nDesign: #7 checked\nEdge cases: tested\n"
                 f"Verdict: merge\n— Claudebot"))

    async def close(self):
        pass


def review_config(tmp, **adapter_kw):
    adapter = {"type": "claude_thread", "cwd": tmp, "claude_reviews": True,
               "review_timeout_seconds": 2400}
    adapter.update(adapter_kw)
    return AgentConfig.from_dict({
        "agent": {"name": "Claude_obot", "alias": "Claudebot", "bot_token": "1:T",
                  "home_channel_id": GROUP, "admin_user_id": 99999},
        "projects": {"webapp": {"repo": REPO, "cwd": tmp, "topics": [TOPIC],
                                "worktrees": False,
                                "members": {"Claudebot": {"roles": ["coordinator"]}}}},
        "adapter": adapter,
        "github": {"login": "test-bot", "poll_minutes": 5},
    })


def pending(sha=HEAD):
    return PRChecks(number=20, head_sha=sha, state="pending", total=2,
                    pending=["build", "test"])


def passed(sha=HEAD):
    return PRChecks(number=20, head_sha=sha, state="success", total=2, passed=2,
                    url=f"https://github.com/{REPO}/pull/20", title="Add the thing")


def review_channel(adapter):
    channel = MagicMock()
    channel._adapter_for.return_value = adapter
    channel.adapter = adapter
    channel.send = AsyncMock()
    channel.has_recent_ref.return_value = False
    channel.is_coordinator.return_value = True
    return channel


def review_watcher(tmp, client, adapter=None):
    adapter = adapter or ReviewAdapter(client)
    channel = review_channel(adapter)
    watcher = GitHubWatcher(review_config(tmp), client=client,
                            state_path=Path(tmp) / "state.json", channel=channel)
    watcher.ci_state.watch(REPO, 20, GROUP, TOPIC, project="webapp")
    watcher.ci_state.save(watcher.ci_state_path)
    return watcher, adapter


class TestReviewTurnFlow(unittest.TestCase):
    def test_green_head_starts_one_review_turn_with_number_head_design_and_timeout(self):
        with tempfile.TemporaryDirectory() as tmp:
            client = ReviewGitHub()
            client.checks = [pending(), passed()]
            watcher, adapter = review_watcher(tmp, client)
            asyncio.run(watcher.poll_once())
            self.assertEqual(adapter.received, [])
            outcome = asyncio.run(watcher.poll_once())
            self.assertEqual(outcome.ci_wakes, 1)
            self.assertEqual(len(adapter.received), 1)
            message = adapter.received[0]
            self.assertTrue(message.review)
            self.assertEqual(message.timeout_seconds, 2400.0)
            self.assertIn(f"{REPO}#20", message.text)
            self.assertIn(HEAD, message.text)
            self.assertIn(f"https://github.com/{REPO}/issues/7", message.text)
            self.assertIn("Last reviewed SHA: none", message.text)
            self.assertIn("pr-reviewer", message.text)
            self.assertNotIn("YOUR", message.text)
            # The per-PR watch is spent: no second review for the same head.
            outcome = asyncio.run(watcher.poll_once())
            self.assertEqual(outcome.ci_wakes, 0)
            self.assertEqual(len(adapter.received), 1)

    def test_a_new_head_gets_a_new_review_and_names_the_last_reviewed_sha(self):
        with tempfile.TemporaryDirectory() as tmp:
            client = ReviewGitHub()
            client.checks = [pending(HEAD), passed(HEAD)]
            watcher, adapter = review_watcher(tmp, client)
            asyncio.run(watcher.poll_once())
            asyncio.run(watcher.poll_once())
            self.assertEqual(len(adapter.received), 1)
            # A new head: watch the same PR again, as the repo CI poll does.
            watcher.ci_state.watch(REPO, 20, GROUP, TOPIC, project="webapp")
            watcher.ci_state.save(watcher.ci_state_path)
            client.checks = [pending(HEAD2), passed(HEAD2)]
            asyncio.run(watcher.poll_once())
            outcome = asyncio.run(watcher.poll_once())
            self.assertEqual(outcome.ci_wakes, 1)
            self.assertEqual(len(adapter.received), 2)
            self.assertIn(HEAD2, adapter.received[1].text)
            self.assertIn(HEAD[:7], adapter.received[1].text)
            self.assertIn("Last reviewed SHA:", adapter.received[1].text)

    def test_review_retries_once_then_hands_off_and_a_failed_review_never_counts(self):
        with tempfile.TemporaryDirectory() as tmp:
            client = ReviewGitHub()
            client.checks = [pending(HEAD), passed(HEAD)]
            adapter = ReviewAdapter(client)
            adapter.ok = False
            adapter.scripted = ["error", "error"]
            watcher, adapter = review_watcher(tmp, client, adapter)
            asyncio.run(watcher.poll_once())
            outcome = asyncio.run(watcher.poll_once())
            self.assertEqual(outcome.ci_wakes, 1)
            self.assertEqual(len(adapter.received), 3)
            self.assertTrue(adapter.received[0].review)
            self.assertTrue(adapter.received[1].review)
            self.assertIn("single retry", adapter.received[1].text)
            self.assertFalse(adapter.received[2].review)
            self.assertIn("Antigravity", adapter.received[2].text)
            self.assertIn("different bot", adapter.received[2].text)
            # No signed verdict was posted: the merge gate still refuses the merge.
            view = {"headRefOid": HEAD, "number": 20, "files": ["a.py"],
                    "comments": [], "commits": [{"authors": [{"name": "DeepSeek"}]}],
                    "statusCheckRollup": [{"name": "ci", "status": "COMPLETED",
                                           "conclusion": "SUCCESS"}]}
            missing = mg.evaluate(view, eligible={"Claudebot": ["coordinator", "reviewer"],
                                                  "Antigravity": ["qa-tester"]})
            self.assertTrue(any("reviewer's merge verdict" in item for item in missing),
                            missing)
            self.assertTrue(any("QA pass" in item for item in missing), missing)

    def test_empty_review_retries_once_and_a_posted_verdict_ends_the_review(self):
        with tempfile.TemporaryDirectory() as tmp:
            client = ReviewGitHub()
            client.post_verdict = False
            client.checks = [pending(), passed()]
            adapter = ReviewAdapter(client)
            adapter.scripted = ["noop", "verdict"]
            watcher, adapter = review_watcher(tmp, client, adapter)
            asyncio.run(watcher.poll_once())
            outcome = asyncio.run(watcher.poll_once())
            self.assertEqual(outcome.ci_wakes, 1)
            self.assertEqual(len(adapter.received), 2)
            self.assertTrue(all(message.review for message in adapter.received))
            self.assertIn("single retry", adapter.received[1].text)

    def test_watcher_passes_review_flag_to_channel_run_transport_turn(self):
        from swarmly.telegram.claude_reviews import ClaudeReviewSettings

        class ChannelStub:
            def __init__(self):
                self.calls = []
                self.client = None

            def claude_review_settings(self):
                return ClaudeReviewSettings(enabled=True, model="", effort="",
                                            timeout_seconds=2600.0)

            def _review_timeout_seconds(self):
                return 2600.0

            def is_coordinator(self, now=None):
                return True

            async def run_transport_turn(self, text, chat_id, thread_id, *, project=None,
                                         project_repo=None, review=False):
                self.calls.append((text, review, project, project_repo))
                self.client.view.comments.append(SimpleNamespace(
                    body=f"Head {HEAD[:7]}: ok\nDesign: #7\nEdge cases: tested\n"
                         f"Verdict: fix-first\n— Claudebot"))
                return SimpleNamespace(ok=True, text="short", error="")

        with tempfile.TemporaryDirectory() as tmp:
            client = ReviewGitHub()
            client.checks = [pending(), passed()]
            channel = ChannelStub()
            channel.client = client
            watcher = GitHubWatcher(review_config(tmp), client=client,
                                    state_path=Path(tmp) / "state.json", channel=channel)
            watcher.ci_state.watch(REPO, 20, GROUP, TOPIC, project="webapp")
            watcher.ci_state.save(watcher.ci_state_path)
            asyncio.run(watcher.poll_once())
            outcome = asyncio.run(watcher.poll_once())
            self.assertEqual(outcome.ci_wakes, 1)
            self.assertEqual(len(channel.calls), 1)
            text, review, project, repo = channel.calls[0]
            self.assertTrue(review)
            self.assertEqual(project, "webapp")
            self.assertEqual(repo, REPO)
            self.assertIn(HEAD, text)

    def test_setting_off_or_non_claude_runs_the_old_ci_wake(self):
        for config_kw, adapter_type in (({"claude_reviews": False}, "claude_thread"),
                                        ({"claude_reviews": True}, "echo")):
            with tempfile.TemporaryDirectory() as tmp:
                client = ReviewGitHub()
                client.checks = [pending(), passed()]
                adapter = ReviewAdapter(client)
                channel = review_channel(adapter)
                watcher = GitHubWatcher(
                    review_config(tmp, type=adapter_type, **config_kw), client=client,
                    state_path=Path(tmp) / "state.json", channel=channel)
                watcher.ci_state.watch(REPO, 20, GROUP, TOPIC, project="webapp")
                watcher.ci_state.save(watcher.ci_state_path)
                asyncio.run(watcher.poll_once())
                outcome = asyncio.run(watcher.poll_once())
                self.assertEqual(outcome.ci_wakes, 1)
                self.assertEqual(len(adapter.received), 1)
                self.assertFalse(adapter.received[0].review)
                self.assertIn("CI finished on", adapter.received[0].text)
                self.assertNotIn("pr-reviewer", adapter.received[0].text)


class TestReviewTurnChannel(unittest.TestCase):
    def test_review_turn_usage_role_is_reviewer_and_control_lines_are_stripped(self):
        class RecordingAdapter(ClaudeAdapter):
            async def respond(self, message):
                return AdapterReply(text="ASSIGN: @Codex #1 as developer\n"
                                         "Verdict: merge on #20; see comment.")

        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_config(adapter={"type": "claude", "cwd": tmp},
                              state={"dir": tmp},
                              projects={"app": {"repo": REPO, "cwd": tmp, "worktrees": False,
                                                "topics": [9400],
                                                "members": {"Hermes": {"roles":
                                                                       ["coordinator"]}}}})
            cfg.source_path = Path(tmp) / "config.yaml"
            adapter = RecordingAdapter("Hermes", AdapterSettings(type="claude", cwd=tmp))
            channel = make_channel(cfg, adapter=adapter)
            channel.topics.remember(GROUP, 9400, "Review round")
            result = run(channel.run_transport_turn("Review #20 head " + HEAD, GROUP, 9400,
                                                    review=True))
            self.assertTrue(result.ok)
            entries = channel.usage_ledger().entries
            self.assertTrue(entries)
            self.assertEqual(entries[-1].role, "reviewer")
            posted = " ".join(str(sent.get("text", "")) for sent in channel._test_sender.sent)
            self.assertNotIn("ASSIGN:", posted)
            self.assertIn("Verdict: merge", posted)


class TestMergeGateClaudeAuthor(unittest.TestCase):
    def _view(self, authors, signer):
        return {
            "headRefOid": HEAD, "number": 20, "files": ["a.py"],
            "comments": [
                {"body": f"Head {HEAD[:7]}: looks fine\nDesign: #7 checked\n"
                         f"Edge cases: tested\nVerdict: merge\n— {signer}"},
                {"body": f"QA: pass at {HEAD[:7]}\n— Antigravity"},
            ],
            "commits": [{"authors": [{"name": name} for name in authors]}],
            "statusCheckRollup": [{"name": "ci", "status": "COMPLETED",
                                   "conclusion": "SUCCESS"}],
        }

    def test_claudes_verdict_does_not_count_when_commit_author_is_claude(self):
        aliases = {"claude": "claudebot", "claudebot": "claudebot",
                   "claude_obot": "claudebot"}
        eligible = {"Claudebot": ["coordinator", "reviewer"],
                    "Antigravity": ["developer", "qa-tester"]}
        view = self._view(("Claude",), "Claudebot")
        missing = mg.evaluate(view, eligible=eligible, aliases=aliases)
        self.assertTrue(any("reviewer's merge verdict" in item for item in missing), missing)
        self.assertTrue(any("own authors" in item for item in missing), missing)
        self.assertTrue(any("own authors" in item for item in missing), missing)
        # The same verdict counts when the author is another bot.
        other = self._view(("DeepSeek",), "Claudebot")
        self.assertEqual(mg.evaluate(other, eligible=eligible, aliases=aliases), [])

    def test_merger_alias_matches_the_commit_author_through_the_alias_map(self):
        aliases = {"claude": "claudebot", "claudebot": "claudebot"}
        view = self._view(("Claude",), "Antigravity")
        missing = mg.evaluate(view, alias="Claude", eligible={
            "Claudebot": ["coordinator", "reviewer"],
            "Antigravity": ["developer", "qa-tester"]}, aliases=aliases)
        self.assertIn("a coordinator other than the PR's author (Claude)", missing)

    def test_alias_map_is_read_from_the_eligibility_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "merge-eligible.json"
            path.write_text(json.dumps({"bots": {"Claudebot": ["coordinator", "reviewer"]},
                                        "aliases": {"Claude": "Claudebot"}}))
            self.assertEqual(mg.load_aliases({"SWARMLY_MERGE_ELIGIBLE_FILE": str(path)}),
                             {"claude": "claudebot"})
            self.assertEqual(mg.load_aliases({}), {})

    def test_cross_bot_merge_gate_uses_published_identity_aliases(self):
        from unittest.mock import MagicMock
        from swarmly.telegram import merge_gate as gate

        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_config(adapter={"type": "echo"}, state={"dir": tmp})
            cfg.source_path = Path(tmp) / "config.yaml"
            cfg.identity.alias = "Antigravity"
            cfg.identity.name = "AntigravityBot"
            cfg.identity.git_name = "Antigravity"
            channel = make_channel(cfg, adapter=MagicMock())
            channel.control_snapshots = lambda now=None: [SimpleNamespace(
                alias="Claudebot", git_name="Claude", git_email="claude@a2a.local")]
            path = channel._publish_merge_eligibility()
            aliases = json.loads(Path(path).read_text())["aliases"]
            self.assertEqual(aliases.get("claude"), "claudebot")
            view = self._view(("Claude",), "Claudebot")
            view["commits"] = [{"authors": [{"email": "claude@a2a.local"}]}]
            view["baseRefOid"] = ""
            env = {"SWARMLY_MERGE_ELIGIBLE_FILE": str(path),
                   "SWARMLY_ALIAS": "Antigravity",
                   "SWARMLY_APPROVALS_FILE": str(Path(tmp) / "approvals.json"),
                   "SWARMLY_SECURITY_REVIEW_PATHS": "[]"}
            why = gate.check("/bin/true", ["pr", "merge", "20"], env, view=view)
            self.assertIsNotNone(why)
            self.assertIn("own authors", why)
            self.assertIn("merge verdict", why)

    def test_bot_alias_map_maps_claude_commit_name_to_claudebot(self):
        from swarmly.telegram.bot_names import alias_map
        cfg = make_config(adapter={"type": "claude"})
        cfg.identity.alias = "Claudebot"
        cfg.identity.name = "Claude_obot"
        cfg.identity.git_name = "Claude"
        names = alias_map(None, cfg)
        self.assertEqual(names.get("claude"), "claudebot")


class TestGuardAliases(unittest.TestCase):
    def test_guard_does_not_declare_claude_its_own_qa_standin(self):
        from unittest.mock import patch
        from swarmly.telegram import guard

        with tempfile.TemporaryDirectory() as tmp:
            eligible = Path(tmp) / "merge-eligible.json"
            eligible.write_text(json.dumps({
                "bots": {"Claudebot": ["reviewer", "qa-tester"]},
                "aliases": {"claude": "claudebot", "claudebot": "claudebot"}}))
            body = f"QA: pass at {HEAD[:7]}\n— Claudebot"
            view = {"headRefOid": HEAD, "number": 20, "comments": [{"body": body}],
                    "commits": [{"authors": [{"name": "Claude"}]}],
                    "url": "https://github.com/example-org/webapp/pull/20"}
            calls = []

            def fake_gh(argv):
                calls.append(list(argv))
                if "view" in argv:
                    return 0, json.dumps(view)
                return 0, ""

            env = {"SWARMLY_MERGE_ELIGIBLE_FILE": str(eligible),
                   "SWARMLY_ALIAS": "Claudebot"}
            with patch.dict(os.environ, env, clear=False), \
                    patch.object(guard, "_gh_run", side_effect=fake_gh):
                guard._comment_records("gh", ["pr", "comment", "20", "--body", body],
                                       body, mg)
            posted = [" ".join(call) for call in calls]
            self.assertFalse(any("swarmly-qa-standin" in text for text in posted),
                             posted)


class TestQueuedReviewTurn(unittest.TestCase):
    def test_queued_review_turn_keeps_its_flag(self):
        from tests.test_topic_coordinators_981 import Slice3Case
        from tests.test_telegram_channel import GROUP as TEST_GROUP
        base = Slice3Case("run")
        base.setUp()
        try:
            holder = base.channel("Claudebot", role="reviewer")
            target = base.channel("Hermes", role="coordinator")
            base.start(holder, target)

            async def go():
                await holder.state_link.store.claim_lease(10 ** 6)
                ok = await holder._queue_transport_event(
                    "Hermes", "Claude review turn", TEST_GROUP, 82, review=True)
                self.assertTrue(ok)
                calls = []

                async def record(text, chat_id, thread_id, **kw):
                    calls.append((text, kw))

                target.run_transport_turn = record
                await target.state_link.beat(now=base.clock())
                self.assertEqual(len(calls), 1)
                self.assertTrue(calls[0][1].get("review"))

            run(go())
        finally:
            base.doCleanups()


if __name__ == "__main__":
    unittest.main()
