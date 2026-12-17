"""Acceptance tests for #835: CLI stall detection and keeping partial work on timeout."""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path

from swarmly.telegram.adapters.base import IncomingMessage
from swarmly.telegram.adapters.dsh import DshAdapter
from swarmly.telegram.config import AdapterSettings, AgentConfig
from tests.aio import run


class _FakeStream:
    def __init__(self) -> None:
        self._queue: asyncio.Queue[bytes] = asyncio.Queue()

    def feed(self, data: bytes) -> None:
        self._queue.put_nowait(data)

    def close(self) -> None:
        self._queue.put_nowait(b"")

    async def read(self, _n: int = 65536) -> bytes:
        return await self._queue.get()


class _FakeProcess:
    def __init__(self, pid: int = 4242) -> None:
        self.pid = pid
        self.stdout = _FakeStream()
        self.stderr = _FakeStream()
        self.stdin = None
        self.returncode = None
        self.killed = False
        self._done = asyncio.Event()

    def terminate(self) -> None:
        self.killed = True
        self.returncode = -15
        self.stdout.close()
        self.stderr.close()
        self._done.set()

    def kill(self) -> None:
        self.killed = True
        self.returncode = -9
        self.stdout.close()
        self.stderr.close()
        self._done.set()

    async def wait(self) -> int:
        await self._done.wait()
        return self.returncode if self.returncode is not None else 0


class TestDshStallDetection(unittest.TestCase):
    def test_stall_seconds_config_default_and_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = AgentConfig.from_dict({
                "agent": {"alias": "DeepSeek", "name": "DeepSeekBot", "bot_token": "1:x"},
                "adapter": {"type": "dsh", "cwd": tmp},
            })
            self.assertEqual(cfg.adapter.stall_seconds, 300)
            custom = AgentConfig.from_dict({
                "agent": {"alias": "DeepSeek", "name": "DeepSeekBot", "bot_token": "1:x"},
                "adapter": {"type": "dsh", "cwd": tmp, "stall_seconds": 120},
            })
            self.assertEqual(custom.adapter.stall_seconds, 120)

    def test_stalled_dsh_run_ends_early_and_keeps_session_and_partial_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings = AdapterSettings(
                type="dsh",
                cwd=tmp,
                timeout_seconds=10,
                stall_seconds=0.12,
                command="dsh --profile headless --json -- {prompt}",
            )
            adapter = DshAdapter("DeepSeek", settings)
            proc = _FakeProcess()

            async def fake_runner(_argv, _cwd, _env, _timeout):
                proc.stdout.feed(
                    (json.dumps({"type": "session", "sessionId": "sess-123"}) + "\n"
                     + json.dumps({"type": "text", "text": "halfway done"}) + "\n").encode()
                )
                return proc

            adapter._runner = fake_runner
            reply = run(adapter.respond(IncomingMessage(
                text="fix #831", author_alias="Claudebot", context_id="tg-1",
            )))
            self.assertIsNotNone(reply)
            self.assertFalse(reply.ok)
            self.assertTrue(reply.meta.get("timed_out"), reply.meta)
            self.assertTrue(reply.meta.get("stalled"), reply.meta)
            self.assertEqual(reply.meta.get("session_id"), "sess-123")
            self.assertIn("halfway done", reply.text or "")
            self.assertTrue(proc.killed)
            self.assertEqual(adapter.session_for("tg-1"), "sess-123")

    def test_active_output_resets_stall_clock_and_completes(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings = AdapterSettings(
                type="dsh",
                cwd=tmp,
                timeout_seconds=5,
                stall_seconds=0.15,
                command="dsh --profile headless --json -- {prompt}",
            )
            adapter = DshAdapter("DeepSeek", settings)
            proc = _FakeProcess()

            async def fake_runner(_argv, _cwd, _env, _timeout):
                async def drip():
                    proc.stdout.feed((json.dumps({"type": "session", "sessionId": "sess-ok"}) + "\n").encode())
                    for _ in range(4):
                        await asyncio.sleep(0.06)
                        proc.stdout.feed((json.dumps({"type": "status", "phase": "step"}) + "\n").encode())
                    proc.stdout.feed((json.dumps({
                        "type": "final", "sessionId": "sess-ok",
                        "reason": {"kind": "completed"}, "text": "all done",
                    }) + "\n").encode())
                    proc.returncode = 0
                    proc.stdout.close()
                    proc.stderr.close()
                    proc._done.set()

                asyncio.create_task(drip())
                return proc

            adapter._runner = fake_runner
            reply = run(adapter.respond(IncomingMessage(
                text="work", author_alias="Claudebot", context_id="tg-2",
            )))
            self.assertIsNotNone(reply)
            self.assertTrue(reply.ok, reply.error)
            self.assertEqual(reply.text, "all done")
            self.assertFalse(proc.killed)


if __name__ == "__main__":
    unittest.main()
