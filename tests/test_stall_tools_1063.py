"""Acceptance tests for #1063: a stalled-turn watchdog that respects tool calls.

A dsh/reasonix turn waiting inside a tool call (e.g. batch/job_output with a 300 s timeout)
must not be killed at the plain stall limit; the open tool call's own timeout plus a small
margin sets the limit while it runs, and a run with no open tool call keeps the old limit.
Times are scaled down so the test does not wait for real minutes.
"""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest

from swarmly.telegram.adapters.base import AdapterSettings, IncomingMessage
from swarmly.telegram.adapters.dsh import DshAdapter
from swarmly.telegram.adapters.reasonix import ReasonixAdapter
from swarmly.telegram.config import AgentConfig, ConfigError
from tests.aio import run
from tests.test_dsh_stall import _FakeProcess


class ToolStallTests(unittest.TestCase):
    def _adapter(self, tmp: str, *, stall: float, timeout: float = 5.0,
                 margin: float = 0.1) -> DshAdapter:
        settings = AdapterSettings(
            type="dsh", cwd=tmp, timeout_seconds=timeout, stall_seconds=stall,
            command="dsh --profile headless --json -- {prompt}",
        )
        adapter = DshAdapter("DeepSeek", settings)
        adapter.tool_timeout_margin = margin
        return adapter

    def test_silent_run_inside_tool_call_within_its_timeout_is_not_killed(self):
        with tempfile.TemporaryDirectory() as tmp:
            adapter = self._adapter(tmp, stall=0.05, margin=0.15)
            proc = _FakeProcess()

            async def fake_runner(_argv, _cwd, _env, _timeout):
                proc.stdout.feed((json.dumps({"type": "session", "sessionId": "sess-1"})
                                  + "\n").encode())
                proc.stdout.feed((json.dumps({
                    "type": "tool_call", "callId": "t1", "tool": "job_output",
                    "input": {"wait": True, "timeout_ms": 200},
                }) + "\n").encode())

                async def finish():
                    # Silent longer than stall_seconds (0.05) but inside the tool call's
                    # own timeout (0.20) plus margin (0.15).
                    await asyncio.sleep(0.15)
                    proc.stdout.feed((json.dumps({
                        "type": "tool_result", "callId": "t1", "status": "completed",
                        "result": "done",
                    }) + "\n").encode())
                    proc.stdout.feed((json.dumps({
                        "type": "final", "sessionId": "sess-1",
                        "reason": {"kind": "completed"}, "text": "all done",
                    }) + "\n").encode())
                    proc.returncode = 0
                    proc.stdout.close()
                    proc.stderr.close()
                    proc._done.set()

                asyncio.create_task(finish())
                return proc

            adapter._runner = fake_runner
            reply = run(adapter.respond(IncomingMessage(
                text="work", author_alias="Claudebot", context_id="tg-tool-1")))
            self.assertIsNotNone(reply)
            self.assertTrue(reply.ok, reply.error)
            self.assertEqual(reply.text, "all done")
            self.assertFalse(proc.killed, "a tool call within its own timeout was killed")

    def test_silent_run_without_open_tool_call_is_still_killed_after_stall_seconds(self):
        with tempfile.TemporaryDirectory() as tmp:
            adapter = self._adapter(tmp, stall=0.08, margin=5.0)
            proc = _FakeProcess()

            async def fake_runner(_argv, _cwd, _env, _timeout):
                proc.stdout.feed((json.dumps({"type": "session", "sessionId": "sess-2"})
                                  + "\n").encode())
                return proc

            adapter._runner = fake_runner
            reply = run(adapter.respond(IncomingMessage(
                text="work", author_alias="Claudebot", context_id="tg-tool-2")))
            self.assertIsNotNone(reply)
            self.assertFalse(reply.ok)
            self.assertTrue((reply.meta or {}).get("stalled"), reply.meta)
            self.assertTrue(proc.killed)

    def test_tool_call_past_its_own_timeout_plus_margin_is_killed_and_logged(self):
        with tempfile.TemporaryDirectory() as tmp:
            adapter = self._adapter(tmp, stall=5.0, timeout=2.0, margin=0.05)
            proc = _FakeProcess()

            async def fake_runner(_argv, _cwd, _env, _timeout):
                proc.stdout.feed((json.dumps({"type": "session", "sessionId": "sess-3"})
                                  + "\n").encode())
                proc.stdout.feed((json.dumps({
                    "type": "tool_call", "callId": "t9", "tool": "job_output",
                    "input": {"wait": True, "timeout_ms": 120},
                }) + "\n").encode())
                return proc

            adapter._runner = fake_runner
            with self.assertLogs("swarmly.telegram.adapter", level="WARNING") as caught:
                reply = run(adapter.respond(IncomingMessage(
                    text="work", author_alias="Claudebot", context_id="tg-tool-3")))
            self.assertIsNotNone(reply)
            self.assertFalse(reply.ok)
            self.assertTrue((reply.meta or {}).get("stalled"), reply.meta)
            self.assertTrue(proc.killed)
            logs = "\n".join(caught.output)
            self.assertIn("job_output", logs,
                          "the killed-run log line must name the last tool call")

    def test_default_stall_limit_for_dsh_and_reasonix_is_above_longest_tool_wait(self):
        with tempfile.TemporaryDirectory() as tmp:
            def _cfg(atype: str):
                return AgentConfig.from_dict({
                    "agent": {"name": "TestBot", "alias": "Test", "bot_token": "tok",
                              "home_channel_id": -100, "admin_user_id": 1},
                    "adapter": {"type": atype, "cwd": tmp},
                    "state": {"backend": "off"},
                })

            self.assertGreater(_cfg("dsh").adapter.stall_seconds, 300)
            self.assertGreater(_cfg("reasonix").adapter.stall_seconds, 300)
            self.assertGreater(DshAdapter.default_stall_seconds, 300)
            self.assertGreater(ReasonixAdapter.default_stall_seconds, 300)
