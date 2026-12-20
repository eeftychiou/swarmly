from __future__ import annotations

import asyncio
import json
import re
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch, MagicMock

from swarmly.telegram.adapters.antigravity import (
    AntigravityAdapter,
    AntigravityThreadAdapter,
    resolve_agentapi,
    ACTIVE_CONVERSATION_FILENAME,
)
from swarmly.telegram.adapters.base import ARGV_PROMPT_LIMIT, IncomingMessage
from swarmly.telegram.config import AdapterSettings


class TestAntigravityAdapter(unittest.TestCase):

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.cwd = Path(self.tmpdir.name).resolve()

    def tearDown(self):
        self.tmpdir.cleanup()

    def _create_mock_summaries_db(self, db_path: Path):
        db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(db_path)
        conn.execute("""
            CREATE TABLE conversation_summaries (
                conversation_id TEXT PRIMARY KEY,
                title TEXT,
                preview TEXT,
                step_count INTEGER,
                last_modified_time datetime,
                workspace_uris TEXT,
                status TEXT,
                source TEXT,
                project_id TEXT,
                agent_name TEXT,
                parent_conversation_id TEXT,
                nesting_depth INTEGER,
                battle_id TEXT,
                winning_conversation_id TEXT,
                not_fully_idle numeric,
                killed numeric,
                last_user_input_time datetime,
                last_user_input_step_index INTEGER,
                app_data_dir TEXT,
                raw_summary BLOB,
                group_id TEXT
            )
        """)

        norm_path = str(self.cwd).replace("\\", "/")
        cwd_uri = "file:///" + norm_path
        other_uri = "file:///c:/Users/User/OtherProject"

        # Convo 1: matching cwd, older
        conn.execute("""
            INSERT INTO conversation_summaries (
                conversation_id, title, last_modified_time, workspace_uris, parent_conversation_id, nesting_depth, killed
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """, ("conv-old", "Old Workspace Convo", "2026-09-19 09:00:00.000", json.dumps([cwd_uri]), "", 0, 0))

        # Convo 2: other workspace, newer
        conn.execute("""
            INSERT INTO conversation_summaries (
                conversation_id, title, last_modified_time, workspace_uris, parent_conversation_id, nesting_depth, killed
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """, ("conv-other", "Other Project", "2026-09-19 10:30:00.000", json.dumps([other_uri]), "", 0, 0))

        # Convo 3: matching cwd, subagent (nesting_depth=1) - should be ignored
        conn.execute("""
            INSERT INTO conversation_summaries (
                conversation_id, title, last_modified_time, workspace_uris, parent_conversation_id, nesting_depth, killed
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """, ("conv-subagent", "Subagent Convo", "2026-09-19 10:25:00.000", json.dumps([cwd_uri]), "conv-target", 1, 0))

        # Convo 4: matching cwd, newest root convo - target!
        conn.execute("""
            INSERT INTO conversation_summaries (
                conversation_id, title, last_modified_time, workspace_uris, parent_conversation_id, nesting_depth, killed
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """, ("conv-target", "Target Workspace Convo", "2026-09-19 10:20:00.000", json.dumps([cwd_uri]), "", 0, 0))

        # Convo 5: matching cwd, killed - should be ignored
        conn.execute("""
            INSERT INTO conversation_summaries (
                conversation_id, title, last_modified_time, workspace_uris, parent_conversation_id, nesting_depth, killed
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """, ("conv-killed", "Killed Convo", "2026-09-19 10:40:00.000", json.dumps([cwd_uri]), "", 0, 1))

        conn.commit()
        conn.close()

    def test_resolve_conversation_auto_from_db(self):
        gemini_dir = self.cwd / ".mock_gemini"
        mock_db = gemini_dir / "antigravity" / "conversation_summaries.db"
        self._create_mock_summaries_db(mock_db)

        settings = AntigravityAdapter.default_settings(cwd=str(self.cwd), conversation="auto")
        adapter = AntigravityAdapter("Antigravity", settings)

        with patch("pathlib.Path.home", return_value=self.cwd / "nonexistent_home"), \
             patch("swarmly.telegram.adapters.antigravity.Path.home", return_value=self.cwd / "fake_home"):
            # Patch the sum_dbs in resolve_conversation
            with patch.object(adapter, "_get_summary_dbs", return_value=[mock_db]):
                res = adapter.resolve_conversation()
                self.assertIsNotNone(res)
                conv_id, title = res
                self.assertEqual(conv_id, "conv-target")
                self.assertEqual(title, "Target Workspace Convo")

    def test_resolve_conversation_from_active_file(self):
        active_file = self.cwd / ACTIVE_CONVERSATION_FILENAME
        active_file.write_text("conv-pinned-file", encoding="utf-8")

        settings = AntigravityAdapter.default_settings(cwd=str(self.cwd), conversation="auto")
        adapter = AntigravityAdapter("Antigravity", settings)
        with patch.object(adapter, "_lookup_conversation", return_value=("conv-pinned-file", "Pinned")):
            res = adapter.resolve_conversation()
            self.assertIsNotNone(res)
            self.assertEqual(res[0], "conv-pinned-file")

    def test_lookup_conversation_unknown_non_uuid_returns_none(self):
        settings = AntigravityAdapter.default_settings(cwd=str(self.cwd))
        adapter = AntigravityAdapter("Antigravity", settings)
        with patch.object(adapter, "_get_summary_dbs", return_value=[]):
            self.assertIsNone(adapter._lookup_conversation("nonexistent-title"))
            test_uuid = "12345678-1234-5678-1234-567812345678"
            self.assertEqual(adapter._lookup_conversation(test_uuid), (test_uuid, test_uuid))

    def test_antigravity_thread_queues_via_agentapi(self):
        test_uuid = "12345678-1234-5678-1234-567812345678"
        settings = AntigravityThreadAdapter.default_settings(cwd=str(self.cwd), conversation=test_uuid)
        adapter = AntigravityThreadAdapter("Antigravity", settings)

        completed = subprocess.CompletedProcess(
            args=["agentapi", "send-message"], returncode=0, stdout='{"ok": true}', stderr=""
        )

        # No endpoint discovery: on Windows it runs tasklist and PowerShell through the same
        # subprocess.run this test counts.
        with patch("swarmly.telegram.adapters.antigravity.resolve_agentapi", return_value="/bin/agentapi"), \
             patch("swarmly.telegram.endpoint.resolve_endpoint", return_value=None), \
             patch("swarmly.telegram.adapters.antigravity.subprocess.run", return_value=completed) as mock_run:
            msg = IncomingMessage(text="please review PR #17", author_alias="Hermes", author_username="example_hermes_bot")
            reply = asyncio.run(adapter.respond(msg))

            self.assertIsNone(reply)
            mock_run.assert_called_once()
            args = mock_run.call_args.args[0]
            self.assertEqual(args[0], "/bin/agentapi")
            self.assertEqual(args[1], "send-message")
            self.assertIn("--title=Telegram: @example_hermes_bot", args[2])
            self.assertEqual(args[3], test_uuid)
            self.assertIn("please review PR #17", args[4])
            self.assertEqual(mock_run.call_args.kwargs.get("encoding"), "utf-8")
            self.assertEqual(mock_run.call_args.kwargs.get("errors"), "replace")

    def test_endpoint_recovery_does_not_block_the_event_loop(self):
        """DISCRIMINATING: recovery must run OFF the channel's single event loop.

        ``resolve_endpoint`` shells out -- a ~1.3s PowerShell/CIM query for the
        live processes, then agentapi probes of up to 5s per candidate. Called
        synchronously from ``async def respond`` it holds the loop for that entire
        duration, so heartbeats stop and concurrent messages queue behind it.
        Measured on this host: 2.4s for a cold ``resolve_endpoint``.

        The observable is loop liveness, not thread identity: a ticker coroutine
        counts how often it is scheduled while recovery is stalling for 0.5s. On
        the loop it gets ~0 ticks; off-loop it gets dozens. The 10-tick threshold
        is far from both, so the test cannot flap on a slow machine.
        """
        import contextlib
        import time as _time
        from swarmly.telegram import endpoint as endpoint_module

        test_uuid = "12345678-1234-5678-1234-567812345678"
        settings = AntigravityThreadAdapter.default_settings(
            cwd=str(self.cwd), conversation=test_uuid)
        adapter = AntigravityThreadAdapter("Antigravity", settings)

        STALL = 0.5
        ticks = 0

        def slow_resolve(*_args, **_kwargs):
            _time.sleep(STALL)              # stands in for the host query + probes
            return endpoint_module.EndpointProbe(
                address="127.0.0.1:1", port="1", source="environment",
                latency_ms=0, csrf_token="stand-in")

        completed = subprocess.CompletedProcess(
            args=["agentapi", "send-message"], returncode=0,
            stdout='{"ok": true}', stderr="")

        async def scenario() -> None:
            nonlocal ticks

            async def ticker() -> None:
                nonlocal ticks
                while True:
                    ticks += 1
                    await asyncio.sleep(0.005)

            beat = asyncio.create_task(ticker())
            try:
                with patch("swarmly.telegram.adapters.antigravity.resolve_agentapi",
                           return_value="/bin/agentapi"), \
                     patch("swarmly.telegram.endpoint.resolve_endpoint",
                           side_effect=slow_resolve), \
                     patch("swarmly.telegram.adapters.antigravity.subprocess.run",
                           return_value=completed):
                    msg = IncomingMessage(text="are you there?", author_alias="Admin")
                    await adapter.respond(msg)
            finally:
                beat.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await beat

        asyncio.run(scenario())

        self.assertGreater(
            ticks, 10,
            "the event loop stopped ticking during endpoint recovery: it is being "
            "called synchronously instead of via asyncio.to_thread")

    def test_antigravity_thread_falls_back_to_agy_when_agentapi_missing(self):
        test_uuid = "12345678-1234-5678-1234-567812345678"
        settings = AntigravityThreadAdapter.default_settings(cwd=str(self.cwd), conversation=test_uuid)
        adapter = AntigravityThreadAdapter("Antigravity", settings)
        adapter.resolve_conversation_model = lambda cid: "gemini-3.8-flash-high"

        completed = subprocess.CompletedProcess(
            args=["agy", "-p"], returncode=0, stdout='done', stderr=""
        )

        with patch("swarmly.telegram.adapters.antigravity.resolve_agentapi", return_value=None), \
             patch("swarmly.telegram.adapters.antigravity.subprocess.run", return_value=completed) as mock_run:
            msg = IncomingMessage(text="status check", author_alias="Hermes")
            reply = asyncio.run(adapter.respond(msg))

            self.assertIsNone(reply)
            mock_run.assert_called_once()
            args = mock_run.call_args.args[0]
            self.assertEqual(args[0:2], ["agy", "-p"])
            self.assertIn("--conversation", args)
            self.assertIn(test_uuid, args)
            self.assertIn("--model", args)
            self.assertIn("gemini-3.8-flash-high", args)
            self.assertEqual(mock_run.call_args.kwargs.get("encoding"), "utf-8")
            self.assertEqual(mock_run.call_args.kwargs.get("errors"), "replace")

    def test_headless_host_does_not_pay_a_discovery_per_message(self):
        """DISCRIMINATING: the negative cache must survive the retry loop.

        On a headless host discovery finds nothing, so `resolve_endpoint` takes
        its negative path. The adapter's retry loop used to call
        `invalidate_cache()` unconditionally on an endpoint failure, which clears
        `_negative_until` -- so attempt 2 always re-read the host. Measured: one
        full `discover()` per message, forever, defeating the constant whose
        docstring promises "one probe per minute".

        The observable is the number of `discover()` calls over three messages: a
        healthy negative cache means one, a defeated one means one per message.
        Counts, not timings, so it cannot flap.
        """
        import os
        from swarmly.telegram import endpoint as endpoint_module

        test_uuid = "12345678-1234-5678-1234-567812345678"
        settings = AntigravityThreadAdapter.default_settings(
            cwd=str(self.cwd), conversation=test_uuid)
        adapter = AntigravityThreadAdapter("Antigravity", settings)
        adapter.allow_blocking_fallback = False        # the transport path

        discoveries = 0

        def counting_discover(*_args, **_kwargs):
            nonlocal discoveries
            discoveries += 1
            return None                                # headless: nothing to find

        # Exactly what agentapi prints when no endpoint was injected.
        failed = subprocess.CompletedProcess(
            args=["agentapi"], returncode=1, stdout="",
            stderr='{"error": "ANTIGRAVITY_LS_ADDRESS is not set"}')

        # The negative cache is module-level, so a preceding test could otherwise
        # leave it warm and the count would be 0 -- passing even with the bug.
        endpoint_module.invalidate_cache()
        # ...and scrub the ambient environment: an inherited ANTIGRAVITY_LS_ADDRESS
        # would take tier 3 and never call discover() at all.
        scrubbed = {k: v for k, v in os.environ.items()
                    if k.startswith("ANTIGRAVITY_")}

        async def scenario():
            for i in range(3):
                msg = IncomingMessage(text=f"ping {i}", author_alias="Admin")
                await adapter.respond(msg)

        try:
            for k in scrubbed:
                os.environ.pop(k, None)
            with patch.object(endpoint_module, "discover",
                              side_effect=counting_discover), \
                 patch("swarmly.telegram.adapters.antigravity.resolve_agentapi",
                       return_value="/bin/agentapi"), \
                 patch("swarmly.telegram.adapters.antigravity.subprocess.run",
                       return_value=failed):
                asyncio.run(scenario())
        finally:
            os.environ.update(scrubbed)

        self.assertEqual(
            discoveries, 1,
            f"discovery ran {discoveries}x for 3 messages on a headless host: the "
            "retry loop is clearing the negative cache, so every message pays a "
            "full host read instead of reusing the negative result for "
            "_NEGATIVE_TTL_SECONDS")

    def test_headless_host_does_not_spawn_a_second_identical_agentapi(self):
        """DISCRIMINATING: one dispatch per message, not two.

        The negative-cache fix stopped the retry re-READING the host, but the
        retry itself still ran: attempt 2 resolved the same `None` straight off
        the negative cache and handed the child byte-identical argv, so the
        second agentapi process could only repeat the first one's exit code and
        reason. Measured before the loop learned to stop: 2.0 agentapi processes
        per message on a headless host.

        The observable is the number of `agentapi` processes over three messages.
        Counts only (and only argv[0] containing "agentapi", so an unrelated
        subprocess call cannot inflate it), so it cannot flap on timing.
        """
        import os
        from swarmly.telegram import endpoint as endpoint_module

        test_uuid = "12345678-1234-5678-1234-567812345678"
        settings = AntigravityThreadAdapter.default_settings(
            cwd=str(self.cwd), conversation=test_uuid)
        adapter = AntigravityThreadAdapter("Antigravity", settings)
        adapter.allow_blocking_fallback = False        # the transport path

        runs = 0
        failed = subprocess.CompletedProcess(
            args=["agentapi"], returncode=1, stdout="",
            stderr='{"error": "ANTIGRAVITY_LS_ADDRESS is not set"}')

        def counting_run(*args, **kwargs):
            nonlocal runs
            argv = args[0] if args else kwargs.get("args", [])
            if argv and "agentapi" in str(argv[0]):
                runs += 1
            return failed

        endpoint_module.invalidate_cache()
        scrubbed = {k: v for k, v in os.environ.items()
                    if k.startswith("ANTIGRAVITY_")}

        async def scenario():
            for i in range(3):
                msg = IncomingMessage(text=f"ping {i}", author_alias="Admin")
                await adapter.respond(msg)

        try:
            for k in scrubbed:
                os.environ.pop(k, None)
            with patch.object(endpoint_module, "discover", return_value=None), \
                 patch("swarmly.telegram.adapters.antigravity.resolve_agentapi",
                       return_value="/bin/agentapi"), \
                 patch("swarmly.telegram.adapters.antigravity.subprocess.run",
                       side_effect=counting_run):
                asyncio.run(scenario())
        finally:
            os.environ.update(scrubbed)

        self.assertEqual(
            runs, 3,
            f"agentapi ran {runs}x for 3 messages ({runs / 3:.1f} per message): "
            "with nothing resolved and recovery not erroring, the retry cannot "
            "differ from attempt 1, so a second process per message is pure cost")

    def test_a_recovery_error_still_retries_the_dispatch(self):
        """INVARIANT: the retry must survive when recovery RAISED.

        This is the guard on the fix above. `resolve_endpoint` returning `None`
        means discovery reached its negative-cache arm, so attempt 2 provably
        cannot differ. An EXCEPTION never reaches that arm, leaving the negative
        cache unarmed -- so attempt 2 does a real discovery and can genuinely
        recover. Skipping the retry in that case would trade a per-message cost
        for a lost recovery path, which is the wrong trade.

        Two messages: the dispatch must still be attempted on both attempts of
        the first, so the count exceeds one per message.
        """
        import os
        from swarmly.telegram import endpoint as endpoint_module

        test_uuid = "12345678-1234-5678-1234-567812345678"
        settings = AntigravityThreadAdapter.default_settings(
            cwd=str(self.cwd), conversation=test_uuid)
        adapter = AntigravityThreadAdapter("Antigravity", settings)
        adapter.allow_blocking_fallback = False

        runs = 0
        failed = subprocess.CompletedProcess(
            args=["agentapi"], returncode=1, stdout="",
            stderr='{"error": "ANTIGRAVITY_LS_ADDRESS is not set"}')

        def counting_run(*args, **kwargs):
            nonlocal runs
            argv = args[0] if args else kwargs.get("args", [])
            if argv and "agentapi" in str(argv[0]):
                runs += 1
            return failed

        def exploding_resolve(*_args, **_kwargs):
            raise RuntimeError("host query blew up")

        endpoint_module.invalidate_cache()
        scrubbed = {k: v for k, v in os.environ.items()
                    if k.startswith("ANTIGRAVITY_")}

        async def scenario():
            msg = IncomingMessage(text="ping", author_alias="Admin")
            await adapter.respond(msg)

        try:
            for k in scrubbed:
                os.environ.pop(k, None)
            with patch.object(endpoint_module, "resolve_endpoint",
                              side_effect=exploding_resolve), \
                 patch("swarmly.telegram.adapters.antigravity.resolve_agentapi",
                       return_value="/bin/agentapi"), \
                 patch("swarmly.telegram.adapters.antigravity.subprocess.run",
                       side_effect=counting_run):
                asyncio.run(scenario())
        finally:
            os.environ.update(scrubbed)

        self.assertEqual(
            runs, 2,
            "a recovery EXCEPTION left the negative cache unarmed, so attempt 2 "
            "can genuinely resolve a working endpoint -- the retry must not be "
            "skipped in that case")

    def test_antigravity_thread_admin_switch_context(self):
        settings = AntigravityThreadAdapter.default_settings(cwd=str(self.cwd), conversation="auto")
        adapter = AntigravityThreadAdapter("Antigravity", settings)

        with patch.object(adapter, "_lookup_conversation", return_value=("new-session-uuid", "New Session")):
            msg = IncomingMessage(
                text="switch context to new-session-uuid",
                author_alias="Admin",
                is_admin=True
            )
            reply = asyncio.run(adapter.respond(msg))
            self.assertIsNotNone(reply)
            self.assertTrue(reply.ok)
            self.assertIn("new-session-uuid", reply.text)
            self.assertEqual(
                (self.cwd / ACTIVE_CONVERSATION_FILENAME).read_text(encoding="utf-8"),
                "new-session-uuid"
            )

    def test_antigravity_adapter_is_stateless_by_default(self):
        gemini_dir = self.cwd / ".mock_gemini"
        mock_db = gemini_dir / "antigravity" / "conversation_summaries.db"
        self._create_mock_summaries_db(mock_db)

        # conversation=None (default for AntigravityAdapter), no .active_conversation file
        settings = AntigravityAdapter.default_settings(cwd=str(self.cwd), conversation=None)
        adapter = AntigravityAdapter("Antigravity", settings)

        with patch.object(adapter, "_get_summary_dbs", return_value=[mock_db]):
            res = adapter.resolve_conversation()
            self.assertIsNone(res)

    def test_antigravity_thread_fallback_syncs_sqlite(self):
        test_uuid = "12345678-1234-5678-1234-567812345678"
        settings = AntigravityThreadAdapter.default_settings(cwd=str(self.cwd), conversation=test_uuid)
        adapter = AntigravityThreadAdapter("Antigravity", settings)

        completed = subprocess.CompletedProcess(
            args=["agy", "-p"], returncode=0, stdout='done', stderr=""
        )

        with patch("swarmly.telegram.adapters.antigravity.resolve_agentapi", return_value=None), \
             patch.object(adapter, "sync_conversation_to_cli") as mock_sync_cli, \
             patch.object(adapter, "sync_conversation_to_ide") as mock_sync_ide, \
             patch("swarmly.telegram.adapters.antigravity.subprocess.run", return_value=completed):
            msg = IncomingMessage(text="status check", author_alias="Hermes")
            reply = asyncio.run(adapter.respond(msg))

            self.assertIsNone(reply)
            mock_sync_cli.assert_called_once_with(test_uuid)
            mock_sync_ide.assert_called_once_with(test_uuid)

    def test_set_active_conversation_updates_in_memory_settings_and_clean_reply(self):
        settings = AntigravityThreadAdapter.default_settings(cwd=str(self.cwd), conversation="initial-uuid")
        adapter = AntigravityThreadAdapter("Antigravity", settings)

        # Test switching to auto
        ok, text = adapter.set_active_conversation("auto")
        self.assertTrue(ok)
        self.assertEqual(adapter.settings.conversation, "auto")
        self.assertNotIn("<code>", text)

        # Test switching to a specific conversation
        with patch.object(adapter, "_lookup_conversation", return_value=("target-uuid", "My Target Convo")), \
             patch.object(adapter, "sync_conversation_to_cli"):
            ok, text = adapter.set_active_conversation("target-uuid")
            self.assertTrue(ok)
            self.assertEqual(adapter.settings.conversation, "target-uuid")
            self.assertNotIn("<code>", text)
            self.assertIn("target-uuid", text)

    def test_lookup_conversation_finds_uuid_in_secondary_db(self):
        db1 = self.cwd / "db1.db"
        db2 = self.cwd / "db2.db"
        for p in (db1, db2):
            conn = sqlite3.connect(p)
            conn.execute("CREATE TABLE conversation_summaries (conversation_id TEXT, title TEXT)")
            conn.commit()
            conn.close()

        target_uuid = "12345678-1234-5678-1234-567812345678"
        conn2 = sqlite3.connect(db2)
        conn2.execute("INSERT INTO conversation_summaries VALUES (?, ?)", (target_uuid, "Secondary DB Title"))
        conn2.commit()
        conn2.close()

        settings = AntigravityAdapter.default_settings(cwd=str(self.cwd))
        adapter = AntigravityAdapter("Antigravity", settings)
        with patch.object(adapter, "_get_summary_dbs", return_value=[db1, db2]):
            res = adapter._lookup_conversation(target_uuid)
            self.assertEqual(res, (target_uuid, "Secondary DB Title"))

    def test_agentapi_title_sanitizes_author(self):
        test_uuid = "12345678-1234-5678-1234-567812345678"
        settings = AntigravityThreadAdapter.default_settings(cwd=str(self.cwd), conversation=test_uuid)
        adapter = AntigravityThreadAdapter("Antigravity", settings)

        completed = subprocess.CompletedProcess(
            args=["agentapi", "send-message"], returncode=0, stdout='{"ok": true}', stderr=""
        )

        # No endpoint discovery: on Windows it runs tasklist and PowerShell through the same
        # subprocess.run this test counts.
        with patch("swarmly.telegram.adapters.antigravity.resolve_agentapi", return_value="/bin/agentapi"), \
             patch("swarmly.telegram.endpoint.resolve_endpoint", return_value=None), \
             patch("swarmly.telegram.adapters.antigravity.subprocess.run", return_value=completed) as mock_run:
            msg = IncomingMessage(text="hello", author_alias="Hermes\nEvil", author_username="@example_hermes_bot")
            asyncio.run(adapter.respond(msg))

            mock_run.assert_called_once()
            args = mock_run.call_args.args[0]
            # Should not have double @ and no newlines
            self.assertEqual(args[2], "--title=Telegram: @example_hermes_bot")

    def test_resolve_conversation_custom_session_passthrough(self):
        settings = AntigravityAdapter.default_settings(cwd=str(self.cwd), conversation="custom-session-slug")
        adapter = AntigravityAdapter("Antigravity", settings)
        with patch.object(adapter, "_get_summary_dbs", return_value=[]):
            res = adapter.resolve_conversation()
            self.assertEqual(res, ("custom-session-slug", "custom-session-slug"))

    def test_non_admin_switch_context_returns_unauthorized(self):
        settings = AntigravityThreadAdapter.default_settings(cwd=str(self.cwd), conversation="auto")
        adapter = AntigravityThreadAdapter("Antigravity", settings)

        msg = IncomingMessage(
            text="switch context to other-session-uuid",
            author_alias="RegularUser",
            is_admin=False
        )
        reply = asyncio.run(adapter.respond(msg))
        self.assertIsNotNone(reply)
        self.assertFalse(reply.ok)
        self.assertIn("Unauthorized", reply.text)
        self.assertIn("Unauthorized", reply.error)

    def test_antigravity_adapter_non_admin_switch_context_returns_unauthorized(self):
        settings = AntigravityAdapter.default_settings(cwd=str(self.cwd))
        adapter = AntigravityAdapter("Antigravity", settings)

        msg = IncomingMessage(
            text="switch context to other-session-uuid",
            author_alias="RegularUser",
            is_admin=False
        )
        reply = asyncio.run(adapter.respond(msg))
        self.assertIsNotNone(reply)
        self.assertFalse(reply.ok)
        self.assertIn("Unauthorized", reply.text)
        self.assertIn("Unauthorized", reply.error)

    def test_switch_context_not_found_populates_error(self):
        settings = AntigravityThreadAdapter.default_settings(cwd=str(self.cwd), conversation="auto")
        adapter = AntigravityThreadAdapter("Antigravity", settings)

        with patch.object(adapter, "_lookup_conversation", return_value=None):
            msg = IncomingMessage(
                text="switch context to nonexistent-uuid",
                author_alias="Admin",
                is_admin=True
            )
            reply = asyncio.run(adapter.respond(msg))
            self.assertIsNotNone(reply)
            self.assertFalse(reply.ok)
            self.assertIn("not found", reply.error)

    def test_build_fallback_argv_omits_conversation_when_auto(self):
        settings = AntigravityThreadAdapter.default_settings(cwd=str(self.cwd), conversation="auto")
        adapter = AntigravityThreadAdapter("Antigravity", settings)

        argv = adapter.build_fallback_argv("my prompt", "auto")
        self.assertNotIn("--conversation", argv)
        self.assertNotIn("auto", argv)

    def test_cli_check_displays_title_for_antigravity_thread(self):
        import io
        from contextlib import redirect_stdout
        from swarmly.telegram.cli import _check
        from swarmly.telegram.config import AgentConfig, AdapterSettings, AgentIdentity

        config = AgentConfig(
            identity=AgentIdentity(alias="Antigravity", name="example_agy_bot", bot_token="fake:token", home_channel_id=-100),
            adapter=AdapterSettings(type="antigravity_thread", conversation="auto")
        )
        f = io.StringIO()
        with redirect_stdout(f):
            asyncio.run(_check(config))
        out = f.getvalue()
        self.assertIn("agentapi send-message --title='Telegram: @author' auto {prompt}", out)


class TestJsonOutputTests(unittest.TestCase):
    """--output-format json: the reply text, the token usage, the conversation id."""

    def adapter(self):
        from swarmly.telegram.adapters.antigravity import AntigravityAdapter
        return AntigravityAdapter("Antigravity", AntigravityAdapter.default_settings())

    def test_usage_and_conversation_come_from_the_json_result(self):
        out = ('{"conversation_id":"818fc5b5","status":"SUCCESS","response":"OK\\n",'
               '"duration_seconds":2.9,"num_turns":1,"usage":{"input_tokens":13182,'
               '"output_tokens":5,"thinking_tokens":7,"cache_read_tokens":100,'
               '"total_tokens":13294}}')
        adapter = self.adapter()
        reply = adapter.parse_output(out, 3.0)
        self.assertTrue(reply.ok)
        self.assertEqual(reply.text, "OK\n")
        self.assertEqual((reply.meta["tokens_fresh_in"], reply.meta["tokens_cache_read"],
                          reply.meta["tokens_out"], reply.meta["tokens_reasoning"]),
                         (13182, 100, 12, 7))
        self.assertNotIn("tokens_cache_write", reply.meta)
        self.assertTrue({key for key in reply.meta if key.startswith("tokens_")}
                        <= set(type(adapter).TOKEN_KINDS))
        self.assertEqual(reply.meta["conversation"], "818fc5b5")

    def test_a_total_that_counts_cache_and_thinking_inside_splits_them(self):
        # The shape agy's headless docs show: total = input + output (10522 + 354).
        out = ('{"status":"SUCCESS","response":"ok","usage":{"input_tokens":10522,'
               '"output_tokens":354,"thinking_tokens":329,"cache_read_tokens":8112,'
               '"total_tokens":10876}}')
        adapter = self.adapter()
        reply = adapter.parse_output(out, 1.0)
        self.assertEqual((reply.meta["tokens_fresh_in"], reply.meta["tokens_cache_read"],
                          reply.meta["tokens_out"], reply.meta["tokens_reasoning"]),
                         (2410, 8112, 354, 329))
        self.assertTrue({key for key in reply.meta if key.startswith("tokens_")}
                        <= set(type(adapter).TOKEN_KINDS))

    def test_the_total_decides_each_part_on_its_own(self):
        from swarmly.telegram.adapters.antigravity import _agy_tokens
        thinking_apart = {"input_tokens": 900, "output_tokens": 50, "thinking_tokens": 30,
                          "cache_read_tokens": 600, "total_tokens": 980}
        self.assertEqual(_agy_tokens(thinking_apart), {
            "tokens_fresh_in": 300, "tokens_cache_read": 600,
            "tokens_out": 80, "tokens_reasoning": 30})
        no_total = {"input_tokens": 900, "output_tokens": 50, "thinking_tokens": 30,
                    "cache_read_tokens": 600}
        self.assertEqual(_agy_tokens(no_total), {
            "tokens_fresh_in": 900, "tokens_cache_read": 600,
            "tokens_out": 80, "tokens_reasoning": 30})
        self.assertEqual(_agy_tokens({}), {})
        from swarmly.telegram.adapters.antigravity import AntigravityAdapter
        for parts in (_agy_tokens(thinking_apart), _agy_tokens(no_total)):
            self.assertTrue(set(parts) <= set(AntigravityAdapter.TOKEN_KINDS))

    def test_a_reported_zero_stays_zero_and_an_unreported_kind_stays_out(self):
        from swarmly.telegram.adapters.antigravity import _agy_tokens
        parts = _agy_tokens({"input_tokens": 100, "output_tokens": 0,
                             "cache_read_tokens": 0})
        self.assertEqual(parts, {"tokens_fresh_in": 100, "tokens_cache_read": 0,
                                 "tokens_out": 0})
        self.assertNotIn("tokens_reasoning", parts)

    def test_a_failed_status_is_a_failed_turn(self):
        reply = self.adapter().parse_output('{"status":"ERROR","response":"quota exceeded"}', 1)
        self.assertFalse(reply.ok)
        self.assertIn("quota exceeded", reply.error)

    def test_a_notice_before_the_json_is_not_the_reply(self):
        out = 'A new version of agy is available.\n{"status":"SUCCESS","response":"done"}'
        reply = self.adapter().parse_output(out, 1.0)
        self.assertEqual(reply.text, "done")

    def test_plain_text_still_works(self):
        reply = self.adapter().parse_output("just text", 1.0)
        self.assertEqual((reply.ok, reply.text), (True, "just text"))


class TestConversationFlags(unittest.TestCase):
    """Issue #9 (brainstorm 2.8): ``agy -c`` is ``--continue``, a flag with no value.

    ``agy --help`` (checked 2026-10-17) reads ``-c   Short alias for --continue`` and
    ``--conversation   Resume a previous conversation by ID``. The parser used to treat
    ``-c`` like ``--conversation`` and read the NEXT token as a conversation id, so
    ``agy -c -p <prompt>`` lost its ``-p`` to the parser.
    """

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.cwd = str(Path(self.tmpdir.name).resolve())

    def adapter(self, command, conversation=None, resolved=None):
        settings = AntigravityAdapter.default_settings(cwd=self.cwd, conversation=conversation)
        settings.command = command
        adapter = AntigravityAdapter("Antigravity", settings)
        self.looked_up = []
        adapter.resolve_conversation = lambda: resolved
        adapter.resolve_conversation_model = lambda cid: self.looked_up.append(cid) or None
        return adapter

    def test_c_is_a_bare_flag_and_does_not_swallow_the_next_token(self):
        adapter = self.adapter("agy -c -p {prompt}")
        argv = adapter.build_argv("hello")
        self.assertEqual(argv, ["agy", "-c", "-p", "hello", "--output-format", "json"])
        self.assertEqual(self.looked_up, [], "no conversation id may be read after -c")

    def test_c_as_the_last_argument_is_harmless(self):
        adapter = self.adapter("agy -p {prompt} -c")
        argv = adapter.build_argv("hello")
        self.assertEqual(argv, ["agy", "-p", "hello", "-c", "--output-format", "json"])

    def test_continue_long_form_is_the_same_flag(self):
        adapter = self.adapter("agy --continue -p {prompt}")
        self.assertEqual(adapter.build_argv("hello"), ["agy", "--continue", "-p", "hello", "--output-format", "json"])
        self.assertEqual(self.looked_up, [])

    def test_the_long_form_still_names_a_conversation(self):
        conv = "12345678-1234-5678-1234-567812345678"
        adapter = self.adapter("agy -p {prompt} --conversation " + conv)
        argv = adapter.build_argv("hello")
        self.assertEqual(argv, ["agy", "-p", "hello", "--conversation", conv, "--output-format", "json"])
        self.assertEqual(self.looked_up, [conv], "the model is inherited for that conversation")

    def test_the_equals_form_is_read_too(self):
        conv = "12345678-1234-5678-1234-567812345678"
        adapter = self.adapter("agy -p {prompt} --conversation=" + conv)
        argv = adapter.build_argv("hello")
        self.assertEqual(argv, ["agy", "-p", "hello", f"--conversation={conv}", "--output-format", "json"])
        self.assertEqual(self.looked_up, [conv])

    def test_a_command_that_names_a_conversation_is_not_per_topic(self):
        for command in ("agy -p {prompt} --conversation abc", "agy -p {prompt} -c",
                        "agy -p {prompt} --continue"):
            adapter = self.adapter(command)
            self.assertFalse(adapter._per_topic(), command)

    def test_the_plain_default_stays_per_topic(self):
        adapter = self.adapter("agy -p {prompt} --print-timeout 20m")
        self.assertTrue(adapter._per_topic())
        self.assertEqual(adapter.build_argv("hello"),
                         ["agy", "-p", "hello", "--print-timeout", "20m", "--output-format", "json"])


if __name__ == "__main__":
    unittest.main()


# Issue #106: ``AgentConfig.from_dict`` merges the developer's real ``.env`` into the
# process-global ``os.environ``; the guard keeps this module's tests from leaking it.
from tests import envguard  # noqa: E402 - last on purpose: the wrapper stays two lines


class TestARuntimePinIsRefusedUnderParallelTurns(unittest.TestCase):
    """Issue #78: with ``max_parallel_turns > 1`` every topic keeps its own conversation, so
    the admin's in-chat switch cannot pin one -- it would interleave the parallel turns and
    leave an ``.active_conversation`` file that makes the next start refuse the config."""

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.cwd = Path(self.tmpdir.name).resolve()
        self.active = self.cwd / ACTIVE_CONVERSATION_FILENAME

    def adapter(self, parallel=1, conversation=None):
        settings = AntigravityAdapter.default_settings(cwd=str(self.cwd),
                                                       conversation=conversation)
        adapter = AntigravityAdapter("Antigravity", settings)
        adapter.use_parallel_limit(parallel)
        adapter.sync_conversation_to_cli = lambda conv_id: None
        return adapter

    def test_a_pin_is_refused_and_writes_nothing(self):
        adapter = self.adapter(parallel=2)
        with patch.object(adapter, "_lookup_conversation",
                          return_value=("target-uuid", "My Target Convo")):
            ok, text = adapter.set_active_conversation("target-uuid")
        self.assertFalse(ok)
        self.assertIn("parallel turns", text)
        self.assertIn("max_parallel_turns", text)
        self.assertIn(adapter.settings.conversation, (None, ""))
        self.assertFalse(self.active.exists(), "a refused switch must not pin the workspace")

    def test_auto_is_a_pin_too(self):
        adapter = self.adapter(parallel=2)
        ok, text = adapter.set_active_conversation("auto")
        self.assertFalse(ok)
        self.assertIn("parallel turns", text)
        self.assertFalse(self.active.exists())

    def test_unpinning_still_works(self):
        adapter = self.adapter(parallel=2, conversation="pinned-uuid")
        self.active.write_text("pinned-uuid", encoding="utf-8")
        ok, text = adapter.set_active_conversation("per-topic")
        self.assertTrue(ok)
        self.assertIn("one conversation per topic", text)
        self.assertEqual(adapter.settings.conversation, "")
        self.assertFalse(self.active.exists())
        self.assertTrue(adapter._per_topic())          # back to one conversation per topic

    def test_at_one_turn_a_switch_is_unchanged(self):
        adapter = self.adapter(parallel=1)
        with patch.object(adapter, "_lookup_conversation",
                          return_value=("target-uuid", "My Target Convo")):
            ok, text = adapter.set_active_conversation("target-uuid")
        self.assertTrue(ok)
        self.assertEqual(adapter.settings.conversation, "target-uuid")
        self.assertEqual(self.active.read_text(encoding="utf-8"), "target-uuid")
        ok, _ = adapter.set_active_conversation("auto")
        self.assertTrue(ok)
        self.assertEqual(adapter.settings.conversation, "auto")

    def test_the_admin_command_path_is_refused_in_chat(self):
        adapter = self.adapter(parallel=2)
        with patch.object(adapter, "_lookup_conversation",
                          return_value=("target-uuid", "My Target Convo")):
            reply = asyncio.run(adapter.respond(IncomingMessage(
                text="switch context to target-uuid", author_alias="Admin", is_admin=True)))
        self.assertIsNotNone(reply)
        self.assertFalse(reply.ok)
        self.assertIn("parallel turns", reply.text)
        self.assertFalse(self.active.exists())


class TestTheChannelTellsTheAdapterTheLimit(unittest.TestCase):
    """Issue #78: the limit reaches the adapter, so the guard is not a dead default."""

    def test_the_channel_passes_max_parallel_turns_to_the_adapter(self):
        from swarmly.telegram.channel import AgentChannel
        from tests.test_telegram_channel import make_config
        config = make_config(limits={"max_parallel_turns": 3, "allow_shared_cwd": True},
                             adapter={"type": "antigravity"})
        channel = AgentChannel(config)
        self.assertEqual(channel.adapter.max_parallel_turns, 3)

    def test_the_default_limit_leaves_the_adapter_at_one(self):
        from swarmly.telegram.channel import AgentChannel
        from tests.test_telegram_channel import make_config
        channel = AgentChannel(make_config(adapter={"type": "antigravity"}))
        self.assertEqual(channel.adapter.max_parallel_turns, 1)


class TestPrintTimeoutAndPartialResult(unittest.TestCase):
    """#856: agy's own --print-timeout must follow timeout_seconds, and a print timeout
    that terminated background tasks must report them (or the partial answer), not
    NO_REPLY."""

    UUID = "12345678-1234-5678-1234-567812345678"
    TASK = ".venv/bin/python -m ruff check . && .venv/bin/python -m pytest -n auto -q tests"

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.cwd = Path(self.tmpdir.name).resolve()

    def tearDown(self):
        self.tmpdir.cleanup()

    def _stderr(self):
        short = ("print timeout after 20m0s while the agent was waiting on 1 background "
                 f"task(s); the response may be incomplete; terminated .../task-907 "
                 f"({self.TASK}, running 6m20s)")
        return ("[agy] print timeout after 20m0s with 1 background task(s) still running; "
                "terminating them\nAGY_ERROR: " + json.dumps({"short_error": short}) + "\n")

    def _stdout(self, response="NO_REPLY\n\nNO_REPLY\n\n"):
        return json.dumps({"conversation_id": "e208b9c7-0000-4000-8000-000000000000",
                           "status": "ERROR", "response": response, "usage": {}})

    def _print_seconds(self, argv):
        value = argv[argv.index("--print-timeout") + 1]
        match = re.fullmatch(r"(\d+)([sm])", value)
        self.assertIsNotNone(match, f"unrecognised --print-timeout {value!r}")
        return int(match.group(1)) * (60 if match.group(2) == "m" else 1)

    def _failed_adapter(self, stdout, stderr, returncode=3):
        out, err = stdout.encode(), stderr.encode()

        class Failed:
            returncode = 0

            async def communicate(self_):
                return out, err

        Failed.returncode = returncode

        async def runner(argv, cwd, env, timeout):
            return Failed()

        settings = AntigravityAdapter.default_settings(cwd=str(self.cwd), conversation=None)
        adapter = AntigravityAdapter("Antigravity", settings, runner=runner)
        adapter.resolve_conversation = lambda: None
        return adapter

    def test_the_default_command_derives_print_timeout_from_timeout_seconds(self):
        adapter = AntigravityAdapter(
            "Antigravity", AdapterSettings(type="antigravity", timeout_seconds=1500))
        adapter.resolve_conversation = lambda: None
        argv = adapter.build_argv("hello")
        seconds = self._print_seconds(argv)
        self.assertGreater(seconds, 1200, argv)      # 23m, not the old fixed 20m
        self.assertLess(seconds, 1500, argv)
        for timeout in (900, 600, 45):
            with self.subTest(timeout=timeout):
                adapter = AntigravityAdapter(
                    "Antigravity", AdapterSettings(type="antigravity", timeout_seconds=timeout))
                adapter.resolve_conversation = lambda: None
                argv = adapter.build_argv("hello")
                secs = self._print_seconds(argv)
                self.assertGreater(secs, 0, argv)
                self.assertLess(secs, timeout, argv)

    def test_default_settings_derives_print_timeout_too(self):
        settings = AntigravityAdapter.default_settings(cwd="/repo", timeout_seconds=1500)
        self.assertIn("--print-timeout 23m", settings.command)
        settings = AntigravityAdapter.default_settings(cwd="/repo", timeout_seconds=600)
        self.assertIn("--print-timeout 9m", settings.command)

    def test_the_thread_fallback_derives_print_timeout_from_timeout_seconds(self):
        for timeout in (1500, 600, 45):
            with self.subTest(timeout=timeout):
                settings = AntigravityThreadAdapter.default_settings(
                    cwd=str(self.cwd), conversation=self.UUID, timeout_seconds=timeout)
                adapter = AntigravityThreadAdapter("Antigravity", settings)
                adapter.resolve_conversation_model = lambda cid: None
                argv = adapter.build_fallback_argv("hi", self.UUID)
                secs = self._print_seconds(argv)
                self.assertGreater(secs, 0, argv)
                self.assertLess(secs, timeout, argv)

    def test_a_print_timeout_reports_the_background_task_not_no_reply(self):
        adapter = self._failed_adapter(self._stdout(), self._stderr())
        reply = asyncio.run(adapter.respond(
            IncomingMessage(text="run the checks", author_alias="Claudebot")))

        self.assertIsNotNone(reply)
        self.assertFalse(reply.ok)
        self.assertNotIn("NO_REPLY", reply.error)
        self.assertNotIn("AGY_ERROR", reply.error)
        self.assertIn("background task", reply.error)
        self.assertIn(self.TASK, reply.error)
        self.assertTrue(reply.meta.get("timed_out"), reply.meta)

    def test_a_print_timeout_keeps_the_partial_answer(self):
        partial = "I reviewed #860 and left two notes."
        adapter = self._failed_adapter(
            self._stdout(partial + "\nNO_REPLY\n"), self._stderr())
        reply = asyncio.run(adapter.respond(
            IncomingMessage(text="run the checks", author_alias="Claudebot")))

        self.assertIsNotNone(reply)
        self.assertFalse(reply.ok)
        self.assertIn(partial, reply.text)
        self.assertIn(partial, reply.error)
        self.assertIn("background task", reply.error)
        self.assertNotIn("NO_REPLY", reply.error)
        self.assertNotIn("AGY_ERROR", reply.error)
        self.assertTrue(reply.meta.get("timed_out"), reply.meta)

    def test_thread_fallback_reports_the_task_and_partial_answer(self):
        partial = "I reviewed #860 and left two notes."
        completed = subprocess.CompletedProcess(
            args=["agy"], returncode=3,
            stdout=self._stdout(partial + "\nNO_REPLY\n"), stderr=self._stderr())
        settings = AntigravityThreadAdapter.default_settings(
            cwd=str(self.cwd), conversation=self.UUID)
        adapter = AntigravityThreadAdapter("Antigravity", settings)
        adapter.resolve_conversation_model = lambda cid: None
        adapter.sync_conversation_to_cli = lambda cid: None
        with patch("swarmly.telegram.adapters.antigravity.resolve_agentapi",
                   return_value=None), \
             patch("swarmly.telegram.adapters.antigravity.subprocess.run",
                   return_value=completed):
            reply = asyncio.run(adapter.respond(
                IncomingMessage(text="do work", author_alias="Admin")))

        self.assertIsNotNone(reply)
        self.assertFalse(reply.ok)
        self.assertIn(partial, reply.text)
        self.assertIn(partial, reply.error)
        self.assertIn("background task", reply.error)
        self.assertNotIn("NO_REPLY", reply.error)
        self.assertNotIn("AGY_ERROR", reply.error)
        self.assertTrue(reply.meta.get("timed_out"), reply.meta)

    def test_a_failed_status_with_only_no_reply_is_not_reported_as_no_reply(self):
        adapter = AntigravityAdapter(
            "Antigravity", AntigravityAdapter.default_settings(cwd=str(self.cwd)))
        reply = adapter.parse_output(
            json.dumps({"status": "ERROR", "response": "NO_REPLY\n\nNO_REPLY\n\n"}), 1.0)
        self.assertFalse(reply.ok)
        self.assertNotIn("NO_REPLY", reply.error)


class TestLongPromptsOffTheCommandLine(unittest.TestCase):
    """#855 (regression of #179): a long prompt rode `agy -p` / `agentapi send-message`
    argv, so on Windows the turn failed to start with WinError 206."""

    PROMPT = "x" * 33_000
    TEST_UUID = "12345678-1234-5678-1234-567812345678"

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.cwd = Path(self.tmpdir.name).resolve()

    def tearDown(self):
        self.tmpdir.cleanup()

    def _prompt_file(self, text):
        match = re.search(r'"([^"]+\.txt)"', text)
        self.assertIsNotNone(match, f"no prompt-file path in {text!r}")
        return Path(match.group(1))

    def _chars(self, argv):
        return sum(len(word) + 3 for word in argv)

    def _base_adapter(self, runner):
        settings = AntigravityAdapter.default_settings(
            cwd=str(self.cwd), conversation="auto")
        adapter = AntigravityAdapter("Antigravity", settings, runner=runner)
        adapter.resolve_conversation = lambda: None
        return adapter

    def test_antigravity_adapter_puts_a_long_prompt_in_a_file(self):
        seen = {}

        class Done:
            returncode = 0

            async def communicate(self):
                return (b'{"conversation_id": "c1", "status": "SUCCESS", '
                        b'"response": "ok", "usage": {}}'), b""

        async def runner(argv, cwd, env, timeout):
            seen["argv"] = list(argv)
            seen["files"] = {}
            for word in argv:
                match = re.search(r'"([^"]+\.txt)"', word)
                if match:
                    path = Path(match.group(1))
                    seen["files"][str(path)] = path.read_text(encoding="utf-8")
            return Done()

        reply = asyncio.run(self._base_adapter(runner).respond(
            IncomingMessage(text=self.PROMPT, author_alias="Admin")))

        self.assertTrue(reply.ok, reply.error)
        argv = seen["argv"]
        self.assertLess(self._chars(argv), ARGV_PROMPT_LIMIT)
        self.assertFalse(any(self.PROMPT in word for word in argv),
                         "the long prompt must not ride the command line")
        self.assertEqual(len(seen["files"]), 1)
        path, content = next(iter(seen["files"].items()))
        self.assertIn(self.PROMPT, content)
        self.assertFalse(Path(path).exists(), "the prompt file must be removed after the run")

    def test_a_short_prompt_still_rides_argv(self):
        seen = {}

        class Done:
            returncode = 0

            async def communicate(self):
                return (b'{"status": "SUCCESS", "response": "ok", "usage": {}}'), b""

        async def runner(argv, cwd, env, timeout):
            seen["argv"] = list(argv)
            return Done()

        reply = asyncio.run(self._base_adapter(runner).respond(
            IncomingMessage(text="status ping", author_alias="Admin")))

        self.assertTrue(reply.ok, reply.error)
        self.assertTrue(any("status ping" in word for word in seen["argv"]))
        self.assertFalse(any(".txt" in word for word in seen["argv"]))

    def test_a_long_prompt_still_starts_a_real_cli(self):
        script = self.cwd / "fake_agy.py"
        script.write_text(
            "import json, sys\n"
            "print(json.dumps({'status': 'SUCCESS',\n"
            " 'response': json.dumps({'argv_chars': sum(len(w) + 3 for w in sys.argv),\n"
            "  'long_arg': any(len(w) > 10000 for w in sys.argv)}),\n"
            " 'conversation_id': 'c1', 'usage': {}}))\n",
            encoding="utf-8")
        settings = AdapterSettings(
            type="antigravity", cwd=str(self.cwd), timeout_seconds=30,
            command=f'"{sys.executable}" fake_agy.py -p {{prompt}}')
        adapter = AntigravityAdapter("Antigravity", settings)
        adapter.resolve_conversation = lambda: None

        reply = asyncio.run(adapter.respond(
            IncomingMessage(text=self.PROMPT, author_alias="Admin")))

        self.assertIsNotNone(reply)
        self.assertTrue(reply.ok, reply.error)
        measured = json.loads(reply.text)
        self.assertFalse(measured["long_arg"],
                         "the CLI was started with the long prompt on argv")
        self.assertLess(measured["argv_chars"], ARGV_PROMPT_LIMIT)

    def _thread_adapter(self):
        settings = AntigravityThreadAdapter.default_settings(
            cwd=str(self.cwd), conversation=self.TEST_UUID)
        return AntigravityThreadAdapter("Antigravity", settings)

    def test_thread_fallback_puts_a_long_prompt_in_a_file(self):
        adapter = self._thread_adapter()
        adapter.resolve_conversation_model = lambda cid: None
        seen = {}

        def fake_run(argv, **kwargs):
            seen["argv"] = list(argv)
            for word in argv:
                match = re.search(r'"([^"]+\.txt)"', word)
                if match:
                    path = Path(match.group(1))
                    seen["content"] = path.read_text(encoding="utf-8")
                    seen["path"] = path
            return subprocess.CompletedProcess(argv, 0, stdout="done", stderr="")

        with patch("swarmly.telegram.adapters.antigravity.resolve_agentapi",
                   return_value=None), \
             patch("swarmly.telegram.adapters.antigravity.subprocess.run",
                   side_effect=fake_run):
            reply = asyncio.run(adapter.respond(
                IncomingMessage(text=self.PROMPT, author_alias="Admin")))

        self.assertIsNone(reply)
        argv = seen["argv"]
        self.assertLess(self._chars(argv), ARGV_PROMPT_LIMIT)
        self.assertFalse(any(self.PROMPT in word for word in argv))
        self.assertIn(self.PROMPT, seen["content"])
        self.assertFalse(seen["path"].exists(),
                         "the fallback prompt file must be removed after the run")

    def test_thread_fallback_removes_the_prompt_file_on_a_failed_run(self):
        adapter = self._thread_adapter()
        adapter.resolve_conversation_model = lambda cid: None
        seen = {}

        def fake_run(argv, **kwargs):
            seen["argv"] = list(argv)
            match = re.search(r'"([^"]+\.txt)"', " ".join(argv))
            if match:
                seen["path"] = Path(match.group(1))
            raise subprocess.TimeoutExpired(argv, 1)

        with patch("swarmly.telegram.adapters.antigravity.resolve_agentapi",
                   return_value=None), \
             patch("swarmly.telegram.adapters.antigravity.subprocess.run",
                   side_effect=fake_run):
            reply = asyncio.run(adapter.respond(
                IncomingMessage(text=self.PROMPT, author_alias="Admin")))

        self.assertIsNotNone(reply)
        self.assertFalse(reply.ok)
        self.assertIn("path", seen, "expected the long prompt in a file")
        self.assertFalse(seen["path"].exists(),
                         "a timed-out fallback run must still remove its prompt file")

    def test_thread_agentapi_puts_a_long_prompt_in_a_file(self):
        adapter = self._thread_adapter()
        completed = subprocess.CompletedProcess(
            args=["agentapi", "send-message"], returncode=0,
            stdout='{"ok": true}', stderr="")
        with patch("swarmly.telegram.adapters.antigravity.resolve_agentapi",
                   return_value="/bin/agentapi"), \
             patch("swarmly.telegram.endpoint.resolve_endpoint", return_value=None), \
             patch("swarmly.telegram.adapters.antigravity.subprocess.run",
                   return_value=completed) as mock_run:
            reply = asyncio.run(adapter.respond(
                IncomingMessage(text=self.PROMPT, author_alias="Hermes")))

        self.assertIsNone(reply)
        argv = mock_run.call_args.args[0]
        self.assertLess(self._chars(argv), ARGV_PROMPT_LIMIT)
        self.assertFalse(any(self.PROMPT in word for word in argv))
        path = self._prompt_file(argv[4])
        self.addCleanup(lambda: path.unlink(missing_ok=True))
        self.assertTrue(path.is_file(),
                        "the queued IDE turn must be able to read the prompt file")
        self.assertIn(self.PROMPT, path.read_text(encoding="utf-8"))

    def test_thread_agentapi_failure_cleans_its_file_before_the_fallback(self):
        adapter = self._thread_adapter()
        adapter.resolve_conversation_model = lambda cid: None
        seen = {"calls": []}

        def fake_run(argv, **kwargs):
            seen["calls"].append(list(argv))
            match = re.search(r'"([^"]+\.txt)"', " ".join(argv))
            path = Path(match.group(1)) if match else None
            if len(seen["calls"]) == 1:
                seen["agentapi_path"] = path
                return subprocess.CompletedProcess(
                    argv, 1, stdout="", stderr='{"error": "bad request"}')
            seen["fallback_path"] = path
            if path is not None:
                seen["fallback_content"] = path.read_text(encoding="utf-8")
            return subprocess.CompletedProcess(argv, 0, stdout="done", stderr="")

        with patch("swarmly.telegram.adapters.antigravity.resolve_agentapi",
                   return_value="/bin/agentapi"), \
             patch("swarmly.telegram.endpoint.resolve_endpoint", return_value=None), \
             patch("swarmly.telegram.adapters.antigravity.subprocess.run",
                   side_effect=fake_run):
            reply = asyncio.run(adapter.respond(
                IncomingMessage(text=self.PROMPT, author_alias="Hermes")))

        self.assertIsNone(reply)
        self.assertEqual(len(seen["calls"]), 2)
        self.assertIn(self.PROMPT, seen["fallback_content"])
        self.assertFalse(seen["agentapi_path"].exists(),
                         "the abandoned agentapi prompt file must be removed")
        self.assertFalse(seen["fallback_path"].exists(),
                         "the fallback prompt file must be removed after the run")

    def test_antigravity_adapter_puts_a_long_prompt_in_the_sandbox_home(self):
        class FakeSandbox:
            def __init__(self, root):
                self.root = Path(root)

            def write_home_file(self, folder, name, text):
                directory = self.root / folder
                directory.mkdir(parents=True, exist_ok=True)
                (directory / name).write_text(text, encoding="utf-8")
                return f"/home/agent/{folder}/{name}"

            def home_path(self, *parts):
                return self.root.joinpath(*parts)

        seen = {}

        class Done:
            returncode = 0

            async def communicate(self):
                return (b'{"status": "SUCCESS", "response": "ok", "usage": {}}'), b""

        sandbox = FakeSandbox(self.cwd / "home")

        async def runner(argv, cwd, env, timeout):
            seen["argv"] = list(argv)
            for word in argv:
                match = re.search(r'"([^"]+\.txt)"', word)
                if match:
                    seen["pointer"] = match.group(1)
                    host = sandbox.home_path(".swarmly-prompts", Path(match.group(1)).name)
                    seen["host"], seen["content"] = host, host.read_text(encoding="utf-8")
            return Done()

        adapter = self._base_adapter(runner)
        adapter.sandbox = sandbox
        reply = asyncio.run(adapter.respond(
            IncomingMessage(text=self.PROMPT, author_alias="Admin")))

        self.assertTrue(reply.ok, reply.error)
        self.assertLess(self._chars(seen["argv"]), ARGV_PROMPT_LIMIT)
        self.assertTrue(seen["pointer"].startswith("/home/agent/.swarmly-prompts/"))
        self.assertIn(self.PROMPT, seen["content"])
        self.assertFalse(seen["host"].exists(),
                         "the sandbox prompt file must be removed after the run")

    def test_antigravity_adapter_removes_the_prompt_file_when_the_run_fails(self):
        seen = {}

        class Failed:
            returncode = 1

            async def communicate(self):
                return b"", b"boom"

        async def runner(argv, cwd, env, timeout):
            for word in argv:
                match = re.search(r'"([^"]+\.txt)"', word)
                if match:
                    seen["path"] = Path(match.group(1))
                    seen["content"] = seen["path"].read_text(encoding="utf-8")
            return Failed()

        reply = asyncio.run(self._base_adapter(runner).respond(
            IncomingMessage(text=self.PROMPT, author_alias="Admin")))

        self.assertFalse(reply.ok)
        self.assertIn(self.PROMPT, seen["content"])
        self.assertFalse(seen["path"].exists(),
                         "a failed run must still remove its prompt file")


def load_tests(loader, tests, pattern):
    return envguard.guard(loader, tests, pattern)


