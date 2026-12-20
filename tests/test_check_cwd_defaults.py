"""Check rules for the working root and the on-by-default sandbox and honeytokens (#819).

Acceptance: ``check`` refuses two bots on one host with the same ``cwd``, warns when ``cwd``
is itself a git checkout, refuses the retired ``workspace.root`` and ``projects:`` sections
with a pointer to the design, and defaults ``sandbox.backend`` to docker and
``security.honeytokens`` to on. Adapters that cannot run in the container default to off
and keep passing ``check``.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from swarmly.telegram import cli, sandbox as sb
from swarmly.telegram.config import AdapterSettings, AgentConfig, ConfigError
from tests.test_telegram_channel import make_config

AGENT = {
    "name": "HermesBot",
    "alias": "Hermes",
    "bot_token": "123456:TEST",
    "home_channel_id": -1001234567890,
    "admin_user_id": 1234567890,
}


def _check_text(cfg: AgentConfig) -> tuple[int, str]:
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = asyncio.run(cli._check(cfg))
    return code, out.getvalue()


def _sibling_config(home: Path, folder: str, alias: str, cwd: Path) -> Path:
    path = home / ".swarmly" / folder / "config.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "agent:\n"
        f"  name: {alias}Bot\n"
        f"  alias: {alias}\n"
        "  bot_token: '1:x'\n"
        "  home_channel_id: -1001234567890\n"
        "  admin_user_id: 1234567890\n"
        "adapter:\n"
        "  type: echo\n"
        f"  cwd: '{cwd}'\n",
        encoding="utf-8",
    )
    return path


class TestRetiredSections(unittest.TestCase):
    def test_workspace_root_is_refused_with_a_pointer_to_the_design(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_config(workspace={"root": tmp})
            problems = cfg.validate()
        self.assertTrue(
            any("workspace.root" in p and "retired" in p.lower()
                and "docs/design/projects-and-topics.md" in p for p in problems),
            problems)

    def test_projects_section_is_refused_with_a_pointer_to_the_design(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = AgentConfig.from_dict({
                "agent": dict(AGENT),
                "adapter": {"type": "echo", "cwd": tmp},
                "projects": {"app": {"repo": "org/app", "cwd": tmp, "topics": [12]}},
            })
            problems = cfg.validate()
        self.assertTrue(
            any("projects:" in p and "retired" in p.lower()
                and "docs/design/projects-and-topics.md" in p for p in problems),
            problems)

    def test_check_reports_the_retired_section(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_config(workspace={"root": tmp})
            code, out = _check_text(cfg)
        self.assertEqual(code, 1)
        self.assertIn("workspace.root", out)
        self.assertIn("docs/design/projects-and-topics.md", out)

    def test_a_leftover_projects_section_stops_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.yaml"
            cfg = AgentConfig.from_dict({
                "agent": dict(AGENT),
                "adapter": {"type": "echo", "cwd": tmp},
                "projects": {"app": {"repo": "org/app", "cwd": tmp, "topics": [12]}},
            }, source_path=path)
            code, out = _check_text(cfg)
        self.assertEqual(code, 1, out)
        self.assertIn("`projects:`", out)

    def test_retired_limits_warn_in_check_without_failing_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.yaml"
            cfg = AgentConfig.from_dict({
                "agent": dict(AGENT),
                "adapter": {"type": "echo", "cwd": tmp},
                "limits": {"work_in_topics": True, "general_turns": "never"},
            }, source_path=path)
            code, out = _check_text(cfg)
        self.assertEqual(code, 0, out)
        self.assertIn("limits.work_in_topics is retired", out)
        self.assertIn("limits.general_turns is retired", out)
        self.assertIn("still honored for now", out)
        self.assertIn("remove it from config.yaml", out)


class TestSharedCwdOnOneHost(unittest.TestCase):
    def test_two_bots_with_the_same_cwd_are_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            shared = root / "shared"
            shared.mkdir()
            home = root / "home"
            mine = _sibling_config(home, "me", "Hermes", shared)
            _sibling_config(home, "other", "Codex", shared)
            data = {
                "agent": dict(AGENT),
                "adapter": {"type": "echo", "cwd": str(shared)},
            }
            with mock.patch.dict(os.environ, {"HOME": str(home),
                                              "USERPROFILE": str(home)}):
                cfg = AgentConfig.from_dict(data, source_path=mine)
                problems = cfg.validate()
        self.assertTrue(
            any("same cwd" in p and "Codex" in p and str(shared) in p for p in problems),
            problems)

    def test_each_bot_with_its_own_cwd_passes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mine_dir = root / "mine"
            other_dir = root / "other"
            mine_dir.mkdir()
            other_dir.mkdir()
            home = root / "home"
            mine = _sibling_config(home, "me", "Hermes", mine_dir)
            _sibling_config(home, "other", "Codex", other_dir)
            data = {
                "agent": dict(AGENT),
                "adapter": {"type": "echo", "cwd": str(mine_dir)},
            }
            with mock.patch.dict(os.environ, {"HOME": str(home),
                                              "USERPROFILE": str(home)}):
                cfg = AgentConfig.from_dict(data, source_path=mine)
                problems = cfg.validate()
        self.assertFalse(any("same cwd" in p for p in problems), problems)

    def test_check_refuses_the_shared_cwd(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            shared = root / "shared"
            shared.mkdir()
            home = root / "home"
            mine = _sibling_config(home, "me", "Hermes", shared)
            _sibling_config(home, "other", "Codex", shared)
            data = {"agent": dict(AGENT),
                    "adapter": {"type": "echo", "cwd": str(shared)}}
            with mock.patch.dict(os.environ, {"HOME": str(home),
                                              "USERPROFILE": str(home)}):
                cfg = AgentConfig.from_dict(data, source_path=mine)
                code, out = _check_text(cfg)
        self.assertEqual(code, 1)
        self.assertIn("same cwd", out)
        self.assertIn("Codex", out)


class TestCwdIsAGitCheckout(unittest.TestCase):
    def test_check_warns_but_passes(self):
        with tempfile.TemporaryDirectory() as tmp:
            checkout = Path(tmp) / "repo"
            (checkout / ".git").mkdir(parents=True)
            cfg = make_config(adapter={"type": "echo", "cwd": str(checkout)})
            code, out = _check_text(cfg)
        self.assertEqual(code, 0, out)
        self.assertIn("git checkout", out)
        self.assertIn("plain folder", out)


class TestDefaults(unittest.TestCase):
    def test_sandbox_defaults_to_docker(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = AgentConfig.from_dict({
                "agent": dict(AGENT),
                "adapter": {"type": "codex", "cwd": tmp},
            })
        self.assertTrue(cfg.sandbox.enabled)
        self.assertEqual(cfg.sandbox.backend, "docker")
        self.assertEqual(sb.SandboxSettings().backend, "docker")
        self.assertEqual(sb.parse_settings(None).backend, "docker")

    def test_sandbox_can_be_turned_off_explicitly(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = AgentConfig.from_dict({
                "agent": dict(AGENT),
                "adapter": {"type": "codex", "cwd": tmp},
                "sandbox": {"backend": "off"},
            })
        self.assertFalse(cfg.sandbox.enabled)

    def test_explicit_false_or_no_backend_is_off_not_the_default(self):
        with tempfile.TemporaryDirectory() as tmp:
            for raw in (False, "false", "no", "none", "off", "OFF"):
                with self.subTest(backend=raw):
                    cfg = AgentConfig.from_dict({
                        "agent": dict(AGENT),
                        "adapter": {"type": "codex", "cwd": tmp},
                        "sandbox": {"backend": raw},
                    })
                    self.assertEqual(cfg.sandbox.backend, "off")
                    self.assertFalse(cfg.sandbox.enabled)
                    self.assertEqual(sb.parse_settings({"backend": raw}).backend, "off")
        # Only a missing (or null) value falls back to the default.
        self.assertEqual(sb.parse_settings({}).backend, "docker")
        self.assertEqual(sb.parse_settings({"backend": None}).backend, "docker")

    def test_unsandboxable_adapters_default_to_off(self):
        for kind in ("codex_thread", "antigravity_thread"):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as tmp:
                data = {
                    "agent": dict(AGENT),
                    "adapter": {"type": kind, "cwd": tmp, "conversation": "current"},
                }
                cfg = AgentConfig.from_dict(data)
                self.assertEqual(cfg.sandbox.backend, "off")
                self.assertFalse(cfg.sandbox.enabled)
                with mock.patch.object(cli, "_missing_program", return_value=None), \
                        mock.patch(
                            "swarmly.telegram.adapters.antigravity.resolve_agentapi",
                            return_value=["/usr/bin/agentapi", "agentapi"]):
                    code, out = _check_text(cfg)
                self.assertEqual(code, 0, out)
                self.assertIn("sandbox", out)
                self.assertIn(kind, out)
                self.assertIn("off", out)

    def test_unsandboxable_adapters_still_refuse_explicit_docker(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ConfigError) as caught:
                AgentConfig.from_dict({
                    "agent": dict(AGENT),
                    "adapter": {"type": "codex_thread", "cwd": tmp,
                                "conversation": "current"},
                    "sandbox": {"backend": "docker"},
                })
        self.assertIn("live session", str(caught.exception))

    def test_honeytokens_default_to_on(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = AgentConfig.from_dict({
                "agent": dict(AGENT),
                "adapter": {"type": "echo", "cwd": tmp},
            })
            self.assertTrue(cfg.security.honeytokens)
            from swarmly import honeytokens
            self.assertIsNotNone(honeytokens.scanner_from_config(cfg))
            off = AgentConfig.from_dict({
                "agent": dict(AGENT),
                "adapter": {"type": "echo", "cwd": tmp},
                "security": {"honeytokens": False},
            })
            self.assertFalse(off.security.honeytokens)
            self.assertIsNone(honeytokens.scanner_from_config(off))

    def test_check_refuses_when_docker_is_missing_for_the_default_sandbox(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = AgentConfig.from_dict({
                "agent": dict(AGENT),
                "adapter": {"type": "codex", "cwd": tmp},
            })
            out = io.StringIO()
            async def fake_telegram(*_args, **_kwargs):
                return "skipped"
            with mock.patch("swarmly.telegram.sandbox.docker_available",
                            return_value=False), \
                    mock.patch.object(cli, "_check_telegram", fake_telegram), \
                    mock.patch("swarmly.telegram.cli.os.path.exists", return_value=True), \
                    mock.patch.object(cli.shutil, "which", return_value="/usr/bin/codex"), \
                    contextlib.redirect_stdout(out):
                code = asyncio.run(cli._check(cfg, live=True))
        self.assertEqual(code, 1)
        self.assertIn("sandbox.backend off", out.getvalue())


if __name__ == "__main__":
    unittest.main()
