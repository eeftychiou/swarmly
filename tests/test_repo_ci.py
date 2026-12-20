"""CI on every open PR of the repo, every poll: a finished run wakes the coordinator once.

Admin, 23 Oct: "Why would the CI watch arm only based on a token-space trigger, which
typically drifts?" Live, round 5.5: the last merge waited an hour because no reply had named
the PR the way the per-PR watch needed. What is watched now comes from GitHub, not a model.
"""

from __future__ import annotations

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, MagicMock

from swarmly.github.client import GitHubClient, PRChecks
from swarmly.github.watch import GitHubWatcher
from tests.test_github_watch import FakeAdapter, make_test_config

GROUP = -1001234567890


def checks(number, sha, state):
    done = state != "pending"
    return PRChecks(number=number, head_sha=sha, state=state, total=7,
                    passed=7 if state == "success" else (6 if state == "failure" else 3),
                    failed=["lint"] if state == "failure" else [],
                    pending=[] if done else ["unittest"], url="", title=f"PR {number}",
                    pr_state="OPEN")


class RepoCITests(unittest.IsolatedAsyncioTestCase):

    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.adapter = FakeAdapter()

    def watcher(self, polls, owed=None, pr_checks=None, **github):
        cfg = make_test_config(self.tmp.name, **github)
        client = MagicMock(spec=GitHubClient)
        client.notifications.return_value = []
        client.issues_with_label.return_value = []
        client.open_pr_checks.side_effect = list(polls)
        if pr_checks is not None:
            client.pr_checks.return_value = pr_checks
        channel = MagicMock()
        channel._adapter_for.return_value = self.adapter
        channel.send = AsyncMock()
        channel.has_recent_ref.return_value = False
        channel.topic_for_text.return_value = (GROUP, 9400)
        # #655: the channel answers whether an open owed row names this head and where it
        # lives; None is "no row", which keeps the repo poll's baseline rule.
        channel.owed_head_wake.return_value = owed
        state = Path(self.tmp.name) / "state.json"
        return lambda: GitHubWatcher(cfg, client=client, state_path=state, channel=channel)

    async def poll(self, make):
        return await make().poll_once()       # a fresh watcher each time, like a restart

    async def test_a_run_seen_running_wakes_the_coordinator_once_when_it_finishes(self):
        make = self.watcher([[checks(230, "474778a", "pending")],
                             [checks(230, "474778a", "success")],
                             [checks(230, "474778a", "success")]])
        await self.poll(make)
        self.assertEqual(self.adapter.received, [])
        outcome = await self.poll(make)
        self.assertEqual(len(self.adapter.received), 1)
        self.assertIn("#230", self.adapter.received[0].text)
        self.assertEqual(outcome.delivered_topics, [(GROUP, 9400)])   # the PR's own topic
        await self.poll(make)
        self.assertEqual(len(self.adapter.received), 1, "one wake per run, not per poll")

    async def test_a_failure_wakes_too(self):
        make = self.watcher([[checks(230, "aaaaaaa", "pending")],
                             [checks(230, "aaaaaaa", "failure")]])
        await self.poll(make)
        await self.poll(make)
        self.assertEqual(len(self.adapter.received), 1)
        self.assertIn("Fix the failing checks", self.adapter.received[0].text)

    async def test_a_ci_wake_uses_the_repo_scoped_registry_link_not_the_first_topic(self):
        from types import SimpleNamespace
        make = self.watcher([[checks(230, "474778a", "pending")],
                             [checks(230, "474778a", "success")]])

        def linked():
            watcher = make()
            watcher.channel.state_link = SimpleNamespace(
                topic_for_refs=lambda refs, repo=None, role=None:
                (GROUP, 55) if repo == "example-org/webapp" and "#230" in refs else None)
            watcher.channel.topic_for_text.return_value = (GROUP, 4444)
            return watcher

        await self.poll(linked)
        outcome = await self.poll(linked)
        self.assertEqual(outcome.delivered_topics, [(GROUP, 55)])
        self.assertEqual(len(self.adapter.received), 1)

    async def test_a_run_already_finished_when_first_seen_wakes_nobody(self):
        """The first poll after a deploy must not replay every old result."""
        make = self.watcher([[checks(229, "7f23954", "success"), checks(231, "50fc5ae", "failure")],
                             [checks(229, "7f23954", "success"), checks(231, "50fc5ae", "failure")]])
        await self.poll(make)
        await self.poll(make)
        self.assertEqual(self.adapter.received, [])

    async def test_a_new_push_is_a_new_run(self):
        make = self.watcher([[checks(230, "2c46748", "pending")],
                             [checks(230, "2c46748", "failure")],
                             [checks(230, "474778a", "pending")],
                             [checks(230, "474778a", "success")]])
        for _ in range(4):
            await self.poll(make)
        self.assertEqual(len(self.adapter.received), 2)

    async def test_a_pr_no_topic_is_linked_to_wakes_nobody(self):
        """A PR the swarm never took on (the admin's own, pushed from elsewhere) is not
        dispatched: live, 5 Dec, #525 set off review rounds nobody asked for."""
        make = self.watcher([[checks(525, "e5b5c12", "pending")],
                             [checks(525, "e5b5c12", "success")]])
        make_one = make

        def unlinked():
            watcher = make_one()
            watcher.channel.topic_for_text.return_value = None
            return watcher

        await self.poll(unlinked)
        outcome = await self.poll(unlinked)
        self.assertEqual(self.adapter.received, [])
        self.assertEqual(outcome.delivered_topics, [])

    async def test_a_topic_linked_after_the_run_still_gets_its_wake(self):
        """Skipping an unlinked PR records nothing, so linking it later wakes for that head
        (and an agent's own per-PR watch on the same key is not spent by the skip)."""
        make = self.watcher([[checks(530, "9274852", "pending")],
                             [checks(530, "9274852", "success")],
                             [checks(530, "9274852", "success")]])
        state = {"linked": False}

        def maybe_linked():
            watcher = make()
            watcher.channel.topic_for_text.return_value = (
                (GROUP, 9400) if state["linked"] else None)
            return watcher

        await self.poll(maybe_linked)
        await self.poll(maybe_linked)
        self.assertEqual(self.adapter.received, [])
        state["linked"] = True
        await self.poll(maybe_linked)
        self.assertEqual(len(self.adapter.received), 1)

    async def test_an_owed_row_on_a_first_seen_green_head_wakes_once(self):
        """#654: a WAIT ci row on the head must not be baselined away. The green is news for
        the waiting bot, so the first poll after a deploy wakes it -- once, in its own topic."""
        make = self.watcher([[checks(654, "1468e2a", "success")],
                             [checks(654, "1468e2a", "success")]],
                            owed=(GROUP, 9400))
        outcome = await self.poll(make)
        self.assertEqual(len(self.adapter.received), 1)
        self.assertIn("#654", self.adapter.received[0].text)
        self.assertEqual(outcome.delivered_topics, [(GROUP, 9400)])
        await self.poll(make)
        self.assertEqual(len(self.adapter.received), 1, "one wake per head, not per poll")

    async def test_a_first_seen_terminal_head_with_no_owed_row_stays_quiet(self):
        make = self.watcher([[checks(229, "7f23954", "success")],
                             [checks(229, "7f23954", "success")]], owed=None)
        outcome = await self.poll(make)
        self.assertEqual(self.adapter.received, [])
        self.assertEqual(outcome.delivered_topics, [])

    async def test_an_owed_row_and_a_per_pr_watch_make_exactly_one_wake(self):
        from swarmly.github.watch import register_ci_watch
        cfg = make_test_config(self.tmp.name)
        # The watcher derives its CI state file from the state path it is given.
        self.assertTrue(register_ci_watch(cfg, "example-org/webapp", 654, GROUP, 12,
                                          state_path=Path(self.tmp.name) / "state-ci.json"))
        make = self.watcher([[checks(654, "1468e2a", "success")],
                             [checks(654, "1468e2a", "success")]],
                            owed=(GROUP, 9400),
                            pr_checks=checks(654, "1468e2a", "success"))
        await self.poll(make)
        self.assertEqual(len(self.adapter.received), 1,
                         "one wake: the owed row's, never a second from the per-PR watch")

    async def test_a_finished_run_on_a_closed_link_still_wakes_and_reopens_it(self):
        """#886: a push (new run) on an open PR whose link was closed still routes there."""
        from types import SimpleNamespace
        make = self.watcher([[checks(230, "474778a", "pending")],
                             [checks(230, "474778a", "success")]])
        reopened = []

        async def activate(thread_id, repo, number, *, is_pr=False):
            reopened.append((thread_id, repo, number, is_pr))
            return True

        def linked():
            watcher = make()
            watcher.channel.state_link = SimpleNamespace(
                closed_topic_for_refs=lambda refs, repo=None, role=None:
                (GROUP, 55) if "#230" in refs else None,
                activate_link=activate)
            watcher.channel.topic_for_text.return_value = None
            watcher.client.ref_kind_state.return_value = ("open", True)
            return watcher

        await self.poll(linked)
        outcome = await self.poll(linked)
        self.assertEqual(outcome.delivered_topics, [(GROUP, 55)])
        self.assertEqual(reopened, [(55, "example-org/webapp", 230, True)])
        self.assertEqual(len(self.adapter.received), 1)

    async def test_it_can_be_turned_off(self):
        make = self.watcher([[checks(230, "474778a", "pending")],
                             [checks(230, "474778a", "success")]], watch_repo_ci=False)
        await self.poll(make)
        await self.poll(make)
        self.assertEqual(self.adapter.received, [])


if __name__ == "__main__":
    unittest.main()
