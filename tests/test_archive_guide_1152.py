"""Acceptance tests for #1152: coordinator ARCHIVE syntax, bare ARCHIVE default and the
guide path in the turn header."""

from __future__ import annotations

import importlib
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from swarmly.telegram import topic_archive as ta
from swarmly.telegram import poll
from swarmly.telegram.adapters import EchoAdapter
from swarmly.telegram.adapters.base import AdapterReply
from swarmly.telegram.roles import load_role
from swarmly.telegram.sandbox import SandboxError
from tests.aio import run
from tests.test_telegram_channel import ADMIN_ID, event, make_channel, make_config

GUIDE = "swarmly/telegram/guide/user-guide.md"


class Recording(EchoAdapter):
    def __init__(self):
        super().__init__("Hermes")
        self.texts = []

    async def respond(self, message):
        self.texts.append(message.text or "")
        return AdapterReply(text="ok")


class FakeSandbox:
    """Only the mount mapping the guide header asks for."""

    def __init__(self, root):
        self.root = Path(root).resolve()
        self.windows = False

    def map_cwd(self, cwd):
        path = Path(cwd).expanduser().resolve()
        try:
            path.relative_to(self.root)
        except ValueError:
            raise SandboxError(f"{path} is not mounted in the sandbox")
        return str(path)


class RoleTextTests(unittest.TestCase):
    def test_the_coordinator_role_gives_the_exact_archive_and_restore_forms(self):
        text = load_role("coordinator").instructions
        self.assertIn("ARCHIVE: <topic id> — <reason>", text)
        self.assertIn("RESTORE: <topic id>", text)


class BareArchiveTests(unittest.TestCase):
    def test_a_bare_archive_line_uses_the_default_reason(self):
        lines, refused = ta.parse_archive_lines_with_refusals("ARCHIVE: 81")
        self.assertEqual(refused, [])
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0].topic_id, 81)
        self.assertEqual(lines[0].reason, "finished (coordinator)")

    def test_an_explicit_archive_reason_is_kept_and_restore_is_unchanged(self):
        lines, refused = ta.parse_archive_lines_with_refusals(
            "ARCHIVE: 82 — all work is done")
        self.assertEqual(refused, [])
        self.assertEqual(lines[0].reason, "all work is done")
        restored = ta.parse_restore_lines("RESTORE: 82")
        self.assertEqual(len(restored), 1)
        self.assertEqual(restored[0].topic_id, 82)
        self.assertEqual(restored[0].reason, "")


class GuideHeaderTests(unittest.TestCase):
    def setUp(self):
        self.guide = importlib.import_module("swarmly.telegram.guide")

    def _brief(self, tmp, *, sandbox=None, patch_guide_path=None):
        adapter = Recording()
        if sandbox is not None:
            adapter.sandbox = sandbox
        channel = make_channel(make_config(adapter={"type": "echo", "cwd": tmp}),
                               adapter=adapter)
        patcher = (mock.patch.object(self.guide, "guide_path", return_value=patch_guide_path)
                   if patch_guide_path is not None else mock.patch.object(
                       self.guide, "guide_path", wraps=self.guide.guide_path))
        with patcher:
            run(channel.handle_event(event(
                "@HermesBot how do I create a project?",
                author_id=ADMIN_ID, username="admin", is_bot=False, message_id=7)))
        self.assertEqual(len(adapter.texts), 1)
        return adapter.texts[0]

    def test_the_turn_header_prefers_the_workspace_copy_of_the_guide(self):
        with tempfile.TemporaryDirectory() as tmp:
            copy = Path(tmp) / GUIDE
            copy.parent.mkdir(parents=True)
            copy.write_text("# guide\n", encoding="utf-8")
            brief = self._brief(tmp)
            self.assertIn(f"Swarmly user guide: {copy.resolve()} — ", brief)
            self.assertNotIn(self.guide.guide_path(), brief)

    def test_the_turn_header_omits_the_guide_when_the_path_is_unreadable(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = str(Path(tmp) / "missing" / "user-guide.md")
            brief = self._brief(tmp, patch_guide_path=missing)
            self.assertIn("@HermesBot how do I create a project?", brief)
            self.assertNotIn("Swarmly user guide:", brief)
            self.assertNotIn("for questions on how to use the swarm", brief)
            self.assertFalse(brief.endswith("\n"), "omitted guide left a trailing break")

    def test_a_sandboxed_turn_omits_a_guide_outside_its_mounts(self):
        with tempfile.TemporaryDirectory() as tmp:
            brief = self._brief(tmp, sandbox=FakeSandbox(tmp))
            self.assertNotIn("Swarmly user guide:", brief)

    def test_a_sandboxed_turn_uses_the_workspace_guide_copy(self):
        with tempfile.TemporaryDirectory() as tmp:
            copy = Path(tmp) / GUIDE
            copy.parent.mkdir(parents=True)
            copy.write_text("# guide\n", encoding="utf-8")
            brief = self._brief(tmp, sandbox=FakeSandbox(tmp))
            self.assertIn(f"Swarmly user guide: {copy.resolve()} — ", brief)

    def test_a_bus_turn_header_follows_the_same_readability_rule(self):
        with tempfile.TemporaryDirectory() as tmp:
            adapter = Recording()
            adapter.sandbox = FakeSandbox(tmp)
            channel = make_channel(make_config(adapter={"type": "echo", "cwd": tmp}),
                                   adapter=adapter)
            message = poll._bus_incoming("please review #1", "Codex", channel.config, "",
                                         channel)
            self.assertNotIn("Swarmly user guide:", message.text)
            copy = Path(tmp) / GUIDE
            copy.parent.mkdir(parents=True)
            copy.write_text("# guide\n", encoding="utf-8")
            message = poll._bus_incoming("please review #1", "Codex", channel.config, "",
                                         channel)
            self.assertIn(f"Swarmly user guide: {copy.resolve()} — ", message.text)

    def test_strip_guide_line_handles_a_workspace_specific_path(self):
        from swarmly.telegram.guide import GUIDE_RULE, strip_guide_line
        text = f"hello\n\nSwarmly user guide: /tmp/ws/{GUIDE} — {GUIDE_RULE}."
        self.assertEqual(strip_guide_line(text), "hello")


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
