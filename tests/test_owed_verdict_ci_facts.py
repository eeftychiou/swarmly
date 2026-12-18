"""#853: a posted verdict or a finished CI run closes the row it answers.

Live, 18 Dec: WAIT lines opened verdict and CI rows, reviewers posted their verdicts and CI
finished, and every row stayed open until the admin closed it by hand. Verdict and CI facts
came only from the round state, which the coordinator no longer writes. These tests pin the
facts the transport itself observes: a peer's posted verdict (Telegram or GitHub) and a
finished GitHub CI run.
"""

from __future__ import annotations

import unittest
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, MagicMock

from swarmly.github.client import PRChecks
from swarmly.telegram import owed as ow
from swarmly.telegram import wait_line
from tests.test_ci_wake import (FakeGitHub, TOPIC as CI_TOPIC, GROUP as CI_GROUP,
                                REPO as CI_REPO, watcher_for, watch_pr)
from tests.test_owed_github_settle import NOW, REPO, channel_with, open_ids
from tests.test_telegram_channel import event, run


FULL_HEAD = "9ebca21" + "0" * 33
FULL_CI_HEAD = "aaa111b" + "1" * 33


def ci_row(number=20, head="aaa111b", repo=CI_REPO):
    return wait_line.parse_line(f"WAIT ci #{number} head {head}", topic="tg-1",
                                repo=repo, at=NOW)


class TestAPostedVerdictClosesItsRow(unittest.TestCase):

    def channel_with_verdict(self, line="WAIT review #289 head 9ebca21 from Antigravity",
                             item="#289"):
        row = wait_line.parse_line(line, topic="tg-1", at=NOW)
        self.channel, self.store = channel_with([row], {item: "open"})
        return self.channel, self.store

    def test_the_debtors_posted_verdict_at_the_head_closes_the_wait_row(self):
        channel, store = self.channel_with_verdict()
        channel._handoff_answered(event(
            f"PR #289 review at {FULL_HEAD}: Verdict: merge, Security: pass\n— Antigravity",
            username="AntigravityBot", thread_id=307, message_id=56))
        rows = store.load()
        self.assertEqual(len(rows), 1)
        self.assertFalse(rows[0].is_open)
        self.assertIn("Antigravity filed", rows[0].closed_by)

    def test_a_verdict_on_another_head_closes_nothing(self):
        channel, store = self.channel_with_verdict()
        channel._handoff_answered(event(
            "PR #289 review at 1111111: Verdict: merge\n— Antigravity",
            username="AntigravityBot", thread_id=307, message_id=56))
        self.assertTrue(store.load()[0].is_open)

    def test_another_bots_verdict_closes_nothing(self):
        channel, store = self.channel_with_verdict()
        channel._handoff_answered(event(
            "PR #289 review at 9ebca21: Verdict: merge\n— Codex",
            username="CodexBot", thread_id=307, message_id=56))
        self.assertTrue(store.load()[0].is_open)

    def test_a_qa_pass_closes_the_qa_wait_row(self):
        channel, store = self.channel_with_verdict(
            "WAIT qa #290 head a1b2c3d from Antigravity", item="#290")
        channel._handoff_answered(event(
            "QA: pass at a1b2c3d\n— Antigravity",
            username="AntigravityBot", thread_id=307, message_id=56))
        self.assertFalse(store.load()[0].is_open)

    def test_a_verdict_on_a_github_comment_closes_the_wait_row(self):
        row = wait_line.parse_line("WAIT review #289 head 9ebca21 from Antigravity",
                                   topic="tg-1", repo=REPO, at=NOW)
        channel, store = channel_with([row], {"#289": "open"})
        channel.owed_verdict_reader = lambda repo, label: [
            {"author": "shared-login",
             "body": f"Reviewed at {FULL_HEAD}.\nVerdict: merge\n— Antigravity"},
        ]
        run(channel.owed_settle_from_github(now=NOW))
        self.assertEqual(open_ids(store), [])
        closed = {row.id: row for row in store.load() if not row.is_open}
        self.assertIn("Antigravity filed merge", closed[row.id].closed_by)

    def test_a_github_review_body_closes_the_wait_row_too(self):
        row = wait_line.parse_line("WAIT review #289 head 9ebca21 from Antigravity",
                                   topic="tg-1", repo=REPO, at=NOW)
        channel, store = channel_with([row], {"#289": "open"})
        channel.owed_verdict_reader = lambda repo, label: [
            {"author": "shared-login",
             "body": "Review at 9ebca21\nVerdict: fix-first\n— Antigravity"},
        ]
        run(channel.owed_settle_from_github(now=NOW))
        self.assertEqual(open_ids(store), [])

    def test_the_pr_view_reader_reads_comments_and_reviews(self):
        from types import SimpleNamespace
        row = wait_line.parse_line("WAIT review #289 head 9ebca21 from Antigravity",
                                   topic="tg-1", repo=REPO, at=NOW)
        channel, store = channel_with([row], {"#289": "open"})
        pr = SimpleNamespace(
            comments=[SimpleNamespace(author="shared-login", body="Ready for review?")],
            reviews=[SimpleNamespace(
                author="shared-login",
                body=f"Reviewed at {FULL_HEAD}.\nVerdict: merge\n— Antigravity")])
        channel._gh_client = SimpleNamespace(pr_view=lambda repo, number: pr)
        run(channel.owed_settle_from_github(now=NOW))
        self.assertEqual(open_ids(store), [])


class TestVerdictParsing(unittest.TestCase):

    def test_security_pass_is_not_a_review_verdict(self):
        self.assertEqual(ow.verdict_in_text("Security: pass at 9ebca21"), "")
        self.assertEqual(ow.verdict_in_text("Verdict: merge, Security: pass"), "merge")

    def test_a_pending_qa_pass_is_not_a_verdict(self):
        self.assertEqual(ow.verdict_in_text("QA: pass pending CI"), "")
        self.assertEqual(ow.verdict_in_text("QA: pass at 9ebca21"), "pass")

    def test_named_heads_ignores_item_numbers(self):
        self.assertEqual(ow.named_heads("PR #1215290 at 9ebca21"), ["9ebca21"])

    def test_pr_view_reads_formal_review_bodies(self):
        import json
        from unittest.mock import patch
        from swarmly.github.client import GitHubClient
        client = GitHubClient()
        data = {"number": 174, "title": "t", "body": "", "author": {"login": "a"},
                "state": "OPEN", "comments": [],
                "reviews": [{"author": {"login": "shared"},
                             "body": "Reviewed at 9ebca21.\nVerdict: merge\n— Antigravity"}]}
        with patch.object(client, "_run", return_value=(0, json.dumps(data), "")):
            pr = client.pr_view("o/r", 174)
        self.assertIsNotNone(pr)
        self.assertEqual([(r.author, r.body) for r in getattr(pr, "reviews", [])],
                         [("shared", "Reviewed at 9ebca21.\nVerdict: merge\n— Antigravity")])


class TestAFinishedCiRunClosesItsRow(unittest.IsolatedAsyncioTestCase):

    def setUp(self):
        self.row = ci_row()
        self.channel, self.store = channel_with([self.row], {})

    def wired_channel(self):
        """A watcher-facing channel that uses the real channels's CI settlement."""
        channel = MagicMock()
        channel.lease_fence.return_value = True
        channel.is_coordinator.return_value = True
        channel.has_recent_ref.return_value = False
        channel.topic_for_text.return_value = (CI_GROUP, CI_TOPIC)
        channel.owed_head_wake.return_value = None
        channel.owed_settle_ci_result.side_effect = (
            lambda **kwargs: self.channel.owed_settle_ci_result(**kwargs))
        return channel

    async def test_a_per_pr_watch_result_closes_the_ci_row(self):
        finished = PRChecks(number=20, head_sha=FULL_CI_HEAD, state="success", total=2,
                            passed=2, url=f"https://github.com/{CI_REPO}/pull/20",
                            title="Add the thing", pr_state="OPEN")
        client = FakeGitHub([finished], kinds={(CI_REPO, 20): ("open", True)})
        with TemporaryDirectory() as tmp:
            watcher = watcher_for(tmp, client, self.wired_channel())
            watcher._wake_on_ci = AsyncMock()
            watch_pr(watcher)
            outcome = await watcher.poll_once()
        self.assertEqual(outcome.errors, [])
        self.assertEqual(open_ids(self.store), [])
        closed = {row.id: row for row in self.store.load() if not row.is_open}
        self.assertIn("CI success", closed[self.row.id].closed_by)

    async def test_a_first_seen_terminal_repo_result_still_closes_the_ci_row(self):
        finished = PRChecks(number=20, head_sha=FULL_CI_HEAD, state="failure", total=3,
                            passed=1, failed=["build"], url="",
                            title="Add the thing", pr_state="OPEN")

        class RepoClient(FakeGitHub):
            def open_pr_checks(self, repo, limit=30):
                return [finished]

        with TemporaryDirectory() as tmp:
            watcher = watcher_for(tmp, RepoClient([]), self.wired_channel())
            watcher._wake_on_ci = AsyncMock()
            outcome = await watcher.poll_once()
        self.assertEqual(outcome.errors, [])
        self.assertEqual(open_ids(self.store), [])


if __name__ == "__main__":
    unittest.main()
