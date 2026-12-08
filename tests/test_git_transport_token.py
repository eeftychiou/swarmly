"""Regression tests for passing github.token_env as GH_TOKEN to transport git calls."""

from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from swarmly.bus import DurableBus
from swarmly.telegram.channel import AgentChannel
from swarmly.telegram.config import ProjectSettings
from swarmly.telegram.projects import ensure_project_checkout
from swarmly.transports import build_transport
from swarmly.transports.git import GitTransport
from tests.test_telegram_channel import FakeSender, make_config


def _clean_env(**extra: str) -> dict:
    env = {k: v for k, v in os.environ.items() if k not in ("GH_TOKEN", "GH_TOKEN_SWARM")}
    env.update(extra)
    return env


class TestGitTransportToken(unittest.TestCase):
    def test_refresh_passes_gh_token_from_token_env(self):
        transport = GitTransport(Path("."), ref="origin/main", token_env="GH_TOKEN_SWARM")
        ok = subprocess.CompletedProcess(args=["git"], returncode=0, stdout="", stderr="")
        with mock.patch.dict(os.environ, _clean_env(GH_TOKEN_SWARM="swarm-secret-123"), clear=True), \
                mock.patch("swarmly.transports.git.subprocess.run", return_value=ok) as run:
            self.assertTrue(transport.refresh())
        env = run.call_args.kwargs["env"]
        self.assertEqual(env["GH_TOKEN"], "swarm-secret-123")

    def test_refresh_leaves_env_unchanged_when_token_env_unset(self):
        transport = GitTransport(Path("."), ref="origin/main", token_env="GH_TOKEN_SWARM")
        ok = subprocess.CompletedProcess(args=["git"], returncode=0, stdout="", stderr="")
        base = _clean_env()
        with mock.patch.dict(os.environ, base, clear=True), \
                mock.patch("swarmly.transports.git.subprocess.run", return_value=ok) as run:
            self.assertTrue(transport.refresh())
        env = run.call_args.kwargs["env"]
        self.assertNotIn("GH_TOKEN", env)
        self.assertEqual(env, base)

    def test_refresh_does_not_overwrite_existing_gh_token(self):
        transport = GitTransport(Path("."), ref="origin/main", token_env="GH_TOKEN_SWARM")
        ok = subprocess.CompletedProcess(args=["git"], returncode=0, stdout="", stderr="")
        with mock.patch.dict(
            os.environ,
            _clean_env(GH_TOKEN="existing-token", GH_TOKEN_SWARM="swarm-secret-123"),
            clear=True,
        ), mock.patch("swarmly.transports.git.subprocess.run", return_value=ok) as run:
            self.assertTrue(transport.refresh())
        self.assertEqual(run.call_args.kwargs["env"]["GH_TOKEN"], "existing-token")

    def test_git_push_and_fetch_get_gh_token_from_token_env(self):
        transport = GitTransport(Path("."), ref="origin/main", token_env="GH_TOKEN_SWARM")
        ok = subprocess.CompletedProcess(args=["git"], returncode=0, stdout="", stderr="")
        with mock.patch.dict(os.environ, _clean_env(GH_TOKEN_SWARM="swarm-secret-456"), clear=True), \
                mock.patch("swarmly.transports.git.subprocess.run", return_value=ok) as run:
            transport._git("push", "origin", "HEAD:main")
        env = run.call_args.kwargs["env"]
        self.assertEqual(env["GH_TOKEN"], "swarm-secret-456")

    def test_git_leaves_env_without_gh_token_when_token_env_unset(self):
        transport = GitTransport(Path("."), ref="origin/main", token_env="GH_TOKEN_SWARM")
        ok = subprocess.CompletedProcess(args=["git"], returncode=0, stdout="", stderr="")
        with mock.patch.dict(os.environ, _clean_env(), clear=True), \
                mock.patch("swarmly.transports.git.subprocess.run", return_value=ok) as run:
            transport._git("push", "origin", "HEAD:main")
        env = run.call_args.kwargs["env"]
        self.assertNotIn("GH_TOKEN", env)

    def test_refresh_failure_does_not_log_token(self):
        secret = "ghp_super_secret_token_do_not_log"
        transport = GitTransport(Path("."), ref="origin/main", token_env="GH_TOKEN_SWARM")
        failed = subprocess.CompletedProcess(
            args=["git"], returncode=128, stdout="",
            stderr="fatal: could not read Username for 'https://github.com'",
        )
        with mock.patch.dict(os.environ, _clean_env(GH_TOKEN_SWARM=secret), clear=True), \
                mock.patch("swarmly.transports.git.subprocess.run", return_value=failed), \
                self.assertLogs("swarmly.transports.git", level="WARNING") as logs:
            self.assertFalse(transport.refresh())
        joined = "\n".join(logs.output)
        self.assertIn("git fetch exited 128", joined)
        self.assertNotIn(secret, joined)

    def test_build_transport_and_durable_bus_thread_token_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            built = build_transport("git", repo=Path(tmp), ref="origin/main",
                                    token_env="GH_TOKEN_SWARM")
            self.assertIsInstance(built, GitTransport)
            self.assertEqual(built.token_env, "GH_TOKEN_SWARM")

            default_built = build_transport("git", repo=Path(tmp))
            self.assertEqual(default_built.token_env, "GH_TOKEN")

            bus = DurableBus(root_dir=Path(tmp), token_env="GH_TOKEN_SWARM")
            self.assertEqual(bus.transport.token_env, "GH_TOKEN_SWARM")

    def test_channel_bus_transport_threads_github_token_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_config(github={"login": "swarm-bot", "token_env": "GH_TOKEN_SWARM"})
            channel = AgentChannel(cfg, sender=FakeSender())
            transport = channel.bus_transport(Path(tmp))
            self.assertIsInstance(transport, GitTransport)
            self.assertEqual(transport.token_env, "GH_TOKEN_SWARM")

            ok = subprocess.CompletedProcess(args=["git"], returncode=0, stdout="", stderr="")
            with mock.patch.dict(os.environ, _clean_env(GH_TOKEN_SWARM="swarm-secret-789"), clear=True), \
                    mock.patch("swarmly.transports.git.subprocess.run", return_value=ok) as run:
                transport.refresh()
            self.assertEqual(run.call_args.kwargs["env"]["GH_TOKEN"], "swarm-secret-789")

    def test_channel_clone_env_and_ensure_project_checkout_token_mapping(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_config(github={"login": "swarm-bot", "token_env": "GH_TOKEN_SWARM"})
            channel = AgentChannel(cfg, sender=FakeSender())

            with mock.patch.dict(os.environ, _clean_env(GH_TOKEN_SWARM="swarm-clone-tok"), clear=True):
                env = channel._clone_env()
                self.assertEqual(env["GH_TOKEN"], "swarm-clone-tok")

                # Even a stub adapter without .environment() gets the configured mapping.
                channel.adapter = SimpleNamespace()
                stub_env = channel._clone_env()
                self.assertEqual(stub_env["GH_TOKEN"], "swarm-clone-tok")

            # Without github config, an operator GH_TOKEN must NOT be leaked into _clone_env or clone.
            no_gh_cfg = make_config()
            no_gh_channel = AgentChannel(no_gh_cfg, sender=FakeSender())
            with mock.patch.dict(
                os.environ,
                _clean_env(GH_TOKEN="operator-tok", GH_TOKEN_SWARM="swarm-clone-tok"),
                clear=True,
            ):
                safe_env = no_gh_channel._clone_env()
                self.assertNotIn("GH_TOKEN", safe_env)

                proj = ProjectSettings(key="app", repo="org/app",
                                       cwd=str(Path(tmp) / "app"), topics=[(None, 1)])
                ok = subprocess.CompletedProcess(args=["git"], returncode=0, stdout="", stderr="")
                with mock.patch("swarmly.telegram.projects.subprocess.run", return_value=ok) as run:
                    ensure_project_checkout(proj, env=safe_env)
                self.assertNotIn("GH_TOKEN", run.call_args.kwargs["env"])

    def test_ensure_project_checkout_maps_explicit_token_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            proj = ProjectSettings(key="app", repo="org/app",
                                   cwd=str(Path(tmp) / "app"), topics=[(None, 1)])
            ok = subprocess.CompletedProcess(args=["git"], returncode=0, stdout="", stderr="")

            with mock.patch.dict(os.environ, _clean_env(GH_TOKEN_SWARM="swarm-clone-999"), clear=True), \
                    mock.patch("swarmly.telegram.projects.subprocess.run", return_value=ok) as run:
                ensure_project_checkout(proj, token_env="GH_TOKEN_SWARM")
            self.assertEqual(run.call_args.kwargs["env"]["GH_TOKEN"], "swarm-clone-999")

            with mock.patch.dict(os.environ, _clean_env(), clear=True), \
                    mock.patch("swarmly.telegram.projects.subprocess.run", return_value=ok) as run:
                ensure_project_checkout(proj, token_env="GH_TOKEN_SWARM")
            self.assertNotIn("GH_TOKEN", run.call_args.kwargs["env"])


if __name__ == "__main__":
    unittest.main()
