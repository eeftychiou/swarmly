"""Regression test for #833: GitHubWatcher.poll_once must not block the event loop."""

from __future__ import annotations

import asyncio
import tempfile
import threading
import unittest
from pathlib import Path

from swarmly.github.watch import GitHubWatcher
from tests.test_telegram_channel import make_config


class _BlockingClient:
    """Fake GitHubClient whose sync calls block until an async task on the loop releases them."""

    def __init__(self, loop_ran: asyncio.Event | None = None) -> None:
        self.entered = threading.Event()
        self.release = threading.Event()
        self.saw_other_thread = False
        self._main_thread = threading.get_ident()

    def _wait(self) -> None:
        if threading.get_ident() != self._main_thread:
            self.saw_other_thread = True
        self.entered.set()
        self.release.wait(timeout=0.5)

    def open_issues(self, _repo: str):
        self._wait()
        return []

    def open_prs(self, _repo: str):
        return []

    def open_pr_checks(self, _repo: str):
        return []

    def notifications(self, repo: str | None = None):
        return []

    def issues_with_label(self, _repo: str, _label: str):
        return []


class TestGitHubWatchDoesNotBlockEventLoop(unittest.TestCase):
    def test_poll_once_offloads_sync_github_calls_so_the_loop_keeps_ticking(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_config(
                github={"login": "swarm-bot", "poll_minutes": 5},
                projects={
                    "app": {
                        "repo": "org/app",
                        "cwd": tmp,
                        "members": {"Hermes": {"roles": ["coordinator"]}},
                    }
                },
            )
            client = _BlockingClient()
            watcher = GitHubWatcher(
                cfg,
                client=client,
                state_path=Path(tmp) / "gh.json",
            )
            loop_ticks = 0
            poll_done = False

            async def scenario() -> None:
                nonlocal loop_ticks, poll_done

                async def ticker() -> None:
                    nonlocal loop_ticks
                    while not client.entered.is_set() and not poll_done:
                        await asyncio.sleep(0.005)
                    if not poll_done:
                        # Only counts if the event loop ticked while poll_once was in flight.
                        loop_ticks += 1
                    client.release.set()

                tick_task = asyncio.create_task(ticker())
                try:
                    await watcher.poll_once()
                finally:
                    poll_done = True
                    client.release.set()
                    await tick_task

            asyncio.run(scenario())
            self.assertEqual(loop_ticks, 1, "event loop was starved while poll_once ran")
            self.assertTrue(client.saw_other_thread, "GitHubClient ran on the event-loop thread")


if __name__ == "__main__":
    unittest.main()
