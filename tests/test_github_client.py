"""Tests for durable GitHub client (swarmly/github/client.py)."""

from __future__ import annotations

import json
import os
import unittest
from unittest.mock import patch

from swarmly.github.client import (GitHubError, GitHubClient, Issue, IssueClose, IssueComment,
                                  Notification, PR)


class TestGitHubClient(unittest.TestCase):
    def setUp(self) -> None:
        self.client = GitHubClient(token_env="TEST_GH_TOKEN", alias="Antigravity")

    def test_client_issue_view_parses_json(self):
        fake_data = {
            "number": 42,
            "title": "Bug in parser",
            "body": "Detailed description",
            "author": {"login": "octocat"},
            "state": "OPEN",
            "labels": [{"name": "bug"}, {"name": "priority"}],
            "assignees": [{"login": "alice"}],
            "comments": [
                {
                    "author": {"login": "bob"},
                    "body": "Looking into this",
                    "createdAt": "2026-10-10T12:00:00Z",
                }
            ],
        }
        with patch.object(self.client, "_run", return_value=(0, json.dumps(fake_data), "")):
            issue = self.client.issue_view("example-org/webapp", 42)
            self.assertIsNotNone(issue)
            assert issue is not None
            self.assertEqual(issue.number, 42)
            self.assertEqual(issue.title, "Bug in parser")
            self.assertEqual(issue.body, "Detailed description")
            self.assertEqual(issue.author, "octocat")
            self.assertEqual(issue.state, "OPEN")
            self.assertEqual(issue.labels, ["bug", "priority"])
            self.assertEqual(issue.assignees, ["alice"])
            self.assertEqual(len(issue.comments), 1)
            self.assertEqual(issue.comments[0].author, "bob")
            self.assertEqual(issue.comments[0].body, "Looking into this")
            self.assertEqual(issue.comments[0].created_at, "2026-10-10T12:00:00Z")

    def test_ref_state_is_one_call_for_an_issue_or_a_pr(self):
        cases = [("open\t\n", "open"), ("closed\t\n", "closed"),
                 ("closed\t2026-10-21T20:17:48Z\n", "merged"), ("weird\t\n", None)]
        for out, want in cases:
            with patch.object(self.client, "_run", return_value=(0, out, "")) as mock_run:
                self.assertEqual(self.client.ref_state("o/r", 63), want)
                mock_run.assert_called_once()
                self.assertIn("repos/o/r/issues/63", mock_run.call_args[0][0])
        with patch.object(self.client, "_run", return_value=(1, "", "HTTP 404")):
            self.assertIsNone(self.client.ref_state("o/r", 63))

    def test_ref_kind_state_reports_kind_and_merged(self):
        cases = [
            ("open\t\tissue\n", ("open", False)),
            ("closed\t\tissue\n", ("closed", False)),
            ("closed\t2026-10-21T20:17:48Z\tpr\n", ("merged", True)),
            ("closed\t\tpr\n", ("closed", True)),
            ("weird\t\tpr\n", None),
        ]
        for out, want in cases:
            with patch.object(self.client, "_run", return_value=(0, out, "")) as run:
                self.assertEqual(self.client.ref_kind_state("o/r", 63), want)
                self.assertIn("repos/o/r/issues/63", run.call_args[0][0])

    def test_pr_view_and_pr_checks_treat_an_issue_number_as_not_a_pr(self):
        """#721: gh answers an issue number with a GraphQL 'Could not resolve to a
        PullRequest' error; that is expected for an issue ref and must not be a warning."""
        graphql = "GraphQL: Could not resolve to a PullRequest with the number of 670."
        for method in (self.client.pr_view, self.client.pr_checks):
            for message in (graphql, "no pull requests found for the branch",
                            "not a pull request"):
                with patch.object(self.client, "_run", return_value=(1, "", message)), \
                        patch("swarmly.github.client.logger.warning") as warned:
                    self.assertIsNone(method("eeftychiou/swarmly", 670))
                warned.assert_not_called()

    def test_pr_view_still_warns_and_returns_none_on_a_real_failure(self):
        with patch.object(self.client, "_run",
                          return_value=(1, "", "HTTP 401: Bad credentials")), \
                patch("swarmly.github.client.logger.warning") as warned:
            self.assertIsNone(self.client.pr_view("eeftychiou/swarmly", 20))
        warned.assert_called_once()
        self.assertIn("pr_view", warned.call_args[0][0])

    def test_pr_checks_raises_and_debugs_on_a_real_failure(self):
        with patch.object(self.client, "_run",
                          return_value=(1, "", "HTTP 401: Bad credentials")), \
                patch("swarmly.github.client.logger.debug") as debugged, \
                patch("swarmly.github.client.logger.warning") as warned:
            with self.assertRaises(GitHubError):
                self.client.pr_checks("eeftychiou/swarmly", 20)
        debugged.assert_called_once()
        self.assertIn("pr_checks", debugged.call_args[0][0])
        warned.assert_not_called()

    def test_pr_checks_raises_on_an_unreadable_answer(self):
        for out in ("not json", "[]", '{"number": "x"}'):
            with self.subTest(out=out), \
                    patch.object(self.client, "_run", return_value=(0, out, "")), \
                    patch("swarmly.github.client.logger.debug") as debugged, \
                    patch("swarmly.github.client.logger.warning") as warned:
                with self.assertRaises(GitHubError):
                    self.client.pr_checks("eeftychiou/swarmly", 20)
                debugged.assert_called_once()
                warned.assert_not_called()

    def test_client_pr_view_parses_json(self):
        fake_data = {
            "number": 174,
            "title": "feat: per-topic routing",
            "body": "PR description",
            "author": {"login": "antigravity"},
            "state": "MERGED",
            "labels": [{"name": "enhancement"}],
            "reviewRequests": [{"login": "codex"}],
            "headRefName": "agents/antigravity/routing",
            "mergeable": "MERGEABLE",
            "headRefOid": "abc123def456",
            "files": [{"path": "docs/ROLES.md"}, {"path": "swarmly/x.py"}],
            "url": "https://github.com/eeftychiou/swarmly/pull/174",
        }
        with patch.object(self.client, "_run", return_value=(0, json.dumps(fake_data), "")):
            pr = self.client.pr_view("eeftychiou/swarmly", 174)
            self.assertIsNotNone(pr)
            assert pr is not None
            self.assertEqual(pr.number, 174)
            self.assertEqual(pr.title, "feat: per-topic routing")
            self.assertEqual(pr.body, "PR description")
            self.assertEqual(pr.author, "antigravity")
            self.assertEqual(pr.state, "MERGED")
            self.assertEqual(pr.labels, ["enhancement"])
            self.assertEqual(pr.reviewers, ["codex"])
            self.assertEqual(pr.head_ref, "agents/antigravity/routing")
            self.assertEqual(pr.mergeable, "MERGEABLE")
            self.assertEqual(pr.head, "abc123def456")
            self.assertEqual(pr.files, ("docs/ROLES.md", "swarmly/x.py"))
            self.assertEqual(pr.url, "https://github.com/eeftychiou/swarmly/pull/174")

    def test_open_prs_requests_head_branch_author_files_and_url(self):
        with patch.object(self.client, "_run", return_value=(0, "[]", "")) as run:
            self.assertEqual(self.client.open_prs("o/r"), [])
        args = run.call_args[0][0]
        self.assertEqual(args[:4], ["pr", "list", "--repo", "o/r"])
        fields = args[args.index("--json") + 1]
        for name in ("headRefOid", "headRefName", "author", "files", "url", "mergeable"):
            self.assertIn(name, fields)

    def test_client_notifications_parses_json(self):
        fake_data = [
            {
                "id": "notif-101",
                "reason": "mention",
                "repository": {"full_name": "example-org/webapp"},
                "subject": {
                    "title": "Please check line 50",
                    "type": "Issue",
                    "url": "https://api.github.com/repos/example-org/webapp/issues/12",
                },
                "updated_at": "2026-10-10T14:30:00Z",
                "unread": True,
            },
            {
                "id": "notif-102",
                "reason": "review_requested",
                "repository": {"full_name": "example-org/shop"},
                "subject": {
                    "title": "New shipping widget",
                    "type": "PullRequest",
                    "url": "https://api.github.com/repos/example-org/shop/pulls/21",
                },
                "updated_at": "2026-10-10T14:35:00Z",
                "unread": False,
            },
        ]
        with patch.object(self.client, "_run", return_value=(0, json.dumps(fake_data), "")):
            notifs = self.client.notifications(repo="example-org/webapp")
            self.assertEqual(len(notifs), 2)
            n1 = notifs[0]
            self.assertEqual(n1.id, "notif-101")
            self.assertEqual(n1.reason, "mention")
            self.assertEqual(n1.repo, "example-org/webapp")
            self.assertEqual(n1.subject_title, "Please check line 50")
            self.assertEqual(n1.subject_type, "Issue")
            self.assertEqual(n1.number, 12)
            self.assertEqual(n1.updated_at, "2026-10-10T14:30:00Z")
            self.assertTrue(n1.unread)

            n2 = notifs[1]
            self.assertEqual(n2.id, "notif-102")
            self.assertEqual(n2.reason, "review_requested")
            self.assertEqual(n2.repo, "example-org/shop")
            self.assertEqual(n2.subject_title, "New shipping widget")
            self.assertEqual(n2.subject_type, "PullRequest")
            self.assertEqual(n2.number, 21)
            self.assertEqual(n2.updated_at, "2026-10-10T14:35:00Z")
            self.assertFalse(n2.unread)

    def test_client_comment_appends_alias_signature(self):
        with patch.object(self.client, "_run", return_value=(0, "", "")) as mock_run:
            ok = self.client.comment("example-org/webapp", 12, "LGTM")
            self.assertTrue(ok)
            mock_run.assert_called_once()
            args = mock_run.call_args[0][0]
            self.assertEqual(args[:4], ["issue", "comment", "12", "--repo"])
            self.assertEqual(args[4], "example-org/webapp")
            self.assertIn("LGTM\n\n— Antigravity", args[6])

    def test_client_comment_does_not_duplicate_existing_signature(self):
        with patch.object(self.client, "_run", return_value=(0, "", "")) as mock_run:
            ok = self.client.comment("example-org/webapp", 12, "Done.\n\n— Antigravity")
            self.assertTrue(ok)
            args = mock_run.call_args[0][0]
            self.assertEqual(args[6], "Done.\n\n— Antigravity")

    def test_client_create_issue_extracts_number(self):
        with patch.object(
            self.client,
            "_run",
            return_value=(0, "https://github.com/example-org/webapp/issues/55\n", ""),
        ) as mock_run:
            num = self.client.create_issue(
                repo="example-org/webapp",
                title="Add caching",
                body="Details",
                assignees=["alice"],
                labels=["enhancement"],
            )
            self.assertEqual(num, 55)
            args = mock_run.call_args[0][0]
            self.assertIn("--assignee", args)
            self.assertIn("alice", args)
            self.assertIn("--label", args)
            self.assertIn("enhancement", args)
            self.assertEqual(args[args.index("--body") + 1], "Details\n\n— Antigravity")

    def test_client_issues_with_label_lists_open_and_closed(self):
        fake_data = [
            {"number": 34, "title": "Round 2 tracking", "body": "", "author": {"login": "claude"},
             "state": "CLOSED", "labels": [{"name": "tracking"}], "assignees": []},
            {"number": 35, "title": "Next round", "body": "", "author": {"login": "claude"},
             "state": "OPEN", "labels": [{"name": "tracking"}],
             "assignees": [{"login": "codex"}]},
        ]
        with patch.object(self.client, "_run", return_value=(0, json.dumps(fake_data), "")) as run:
            issues = self.client.issues_with_label("example-org/webapp", "tracking")
            args = run.call_args[0][0]
        self.assertEqual([(i.number, i.state) for i in issues], [(34, "CLOSED"), (35, "OPEN")])
        self.assertEqual(issues[1].assignees, ["codex"])
        self.assertEqual(args[:3], ["issue", "list", "--repo"])
        self.assertEqual(args[args.index("--label") + 1], "tracking")

    def test_an_unanswerable_issue_list_is_an_error_not_an_empty_round(self):
        with patch.object(self.client, "_run", return_value=(1, "", "HTTP 401: Bad credentials")):
            with self.assertRaises(GitHubError):
                self.client.issues_with_label("repo", "tracking")

    def test_issue_comments_reads_repo_comments_since_a_cursor(self):
        """#875: read issue and PR conversation comments directly from the repo endpoint."""
        self.assertTrue(hasattr(self.client, "issue_comments"),
                        "GitHubClient.issue_comments is missing")
        raw = [
            {"id": 7847658336, "user": {"login": "alice"}, "body": "hello",
             "created_at": "2026-12-18T09:00:00Z", "updated_at": "2026-12-18T09:01:00Z",
             "issue_url": "https://api.github.com/repos/o/r/issues/286",
             "html_url": "https://github.com/o/r/pull/286#issuecomment-7847658336"},
            {"id": 7847658337, "user": {"login": "bob"}, "body": "second",
             "created_at": "2026-12-18T09:02:00Z", "updated_at": "2026-12-18T09:02:00Z",
             "issue_url": "https://api.github.com/repos/o/r/issues/287",
             "html_url": "https://github.com/o/r/issues/287#issuecomment-7847658337"},
        ]
        with patch.object(self.client, "_run", return_value=(0, json.dumps(raw), "")) as run:
            comments = self.client.issue_comments("o/r", since="2026-12-18T08:00:00Z")
        self.assertEqual([(c.id, c.number, c.author, c.body) for c in comments],
                         [("7847658336", 286, "alice", "hello"),
                          ("7847658337", 287, "bob", "second")])
        self.assertEqual(comments[0].url,
                         "https://github.com/o/r/pull/286#issuecomment-7847658336")
        endpoint = run.call_args[0][0][-1]
        self.assertIn("repos/o/r/issues/comments", endpoint)
        self.assertIn("since=2026-12-18", endpoint)

    def test_issue_comments_raises_when_gh_cannot_answer(self):
        self.assertTrue(hasattr(self.client, "issue_comments"),
                        "GitHubClient.issue_comments is missing")
        with patch.object(self.client, "_run",
                          return_value=(1, "", "HTTP 401: Bad credentials")):
            with self.assertRaises(GitHubError):
                self.client.issue_comments("o/r")

    def test_issue_close_info_reads_who_closed_it_and_when(self):
        out = "efty-swarm-bot\t2026-12-18T11:09:54Z\n"
        with patch.object(self.client, "_run", return_value=(0, out, "")) as run:
            self.assertEqual(self.client.issue_close_info("o/r", 857),
                             ("efty-swarm-bot", "2026-12-18T11:09:54Z"))
            self.assertIn("repos/o/r/issues/857", run.call_args[0][0])
        # Not closed, unreadable or a failed call is None, never "not closed by us".
        for args in ((0, "\t\n", ""), (0, "garbage", ""), (1, "", "HTTP 404")):
            with patch.object(self.client, "_run", return_value=args):
                self.assertIsNone(self.client.issue_close_info("o/r", 857))

    def test_issue_close_details_reads_actor_reason_and_closing_comment(self):
        issue = "efty-swarm-bot\t2026-12-20T11:38:47Z\tcompleted\tclosed\n"
        comments = (
            '{"author": "efty-swarm-bot", "body": "earlier", '
            '"created_at": "2026-12-20T11:30:00Z"}\n'
            '{"author": "efty-swarm-bot", "body": "Closed on the admin\'s go (#901).", '
            '"created_at": "2026-12-20T11:38:45Z"}\n'
        )
        with patch.object(self.client, "_run",
                          side_effect=[(0, issue, ""), (0, comments, "")]) as run:
            details = self.client.issue_close_details("o/r", 620)
        self.assertEqual(details, IssueClose(actor="efty-swarm-bot",
                                             state_reason="completed",
                                             closed_at="2026-12-20T11:38:47Z",
                                             comment="Closed on the admin\'s go (#901)."))
        self.assertIn("repos/o/r/issues/620", run.call_args_list[0][0][0])
        second = run.call_args_list[1][0][0]
        self.assertIn("repos/o/r/issues/620/comments", second)
        self.assertIn("--paginate", second)
        self.assertIn("2026-12-20T11:38:47Z", " ".join(second))

    def test_issue_close_details_quotes_only_a_recent_comment_by_the_closer(self):
        issue = "efty-swarm-bot\t2026-12-20T11:38:47Z\tcompleted\tclosed\n"
        comments = (
            '{"author": "efty-swarm-bot", "body": "stale", '
            '"created_at": "2026-12-19T10:00:00Z"}\n'
            '{"author": "alice", "body": "someone else", '
            '"created_at": "2026-12-20T11:38:40Z"}\n'
            '{"author": "efty-swarm-bot", "body": "Closed on the admin\'s go (#901).", '
            '"created_at": "2026-12-20T11:38:45Z"}\n'
            '{"author": "efty-swarm-bot", "body": "post-close chatter", '
            '"created_at": "2026-12-20T12:30:00Z"}\n'
        )
        with patch.object(self.client, "_run",
                          side_effect=[(0, issue, ""), (0, comments, "")]):
            details = self.client.issue_close_details("o/r", 620)
        self.assertEqual(details.comment, "Closed on the admin\'s go (#901).")

    def test_issue_close_details_drops_foreign_or_stale_closing_comments(self):
        issue = "efty-swarm-bot\t2026-12-20T11:38:47Z\tcompleted\tclosed\n"
        cases = [
            [{"author": "efty-swarm-bot", "body": "weeks old",
              "created_at": "2026-12-01T09:00:00Z"}],
            [{"author": "alice", "body": "recent but not the closer",
              "created_at": "2026-12-20T11:38:45Z"}],
            [{"author": "efty-swarm-bot", "body": "ten minutes before the close",
              "created_at": "2026-12-20T11:28:00Z"}],
            [{"author": "efty-swarm-bot", "body": "no timestamp at all"}],
        ]
        for comments in cases:
            raw = "".join(json.dumps(item) + "\n" for item in comments)
            with patch.object(self.client, "_run",
                              side_effect=[(0, issue, ""), (0, raw, "")]):
                details = self.client.issue_close_details("o/r", 620)
            self.assertEqual(details.comment, "", comments)

    def test_issue_close_details_is_none_for_unknown_or_open(self):
        cases = [
            ((0, "efty-swarm-bot\t2026-12-20T11:38:47Z\tcompleted\topen\n", ""), None),
            ((0, "\t\n", ""), None),
            ((0, "garbage", ""), None),
            ((1, "", "HTTP 404"), None),
        ]
        for answer, want in cases:
            with patch.object(self.client, "_run", return_value=answer):
                self.assertEqual(self.client.issue_close_details("o/r", 620), want)
        with patch.object(self.client, "_run",
                          side_effect=[(0, "bot\t2026-12-20T11:38:47Z\t\tclosed\n", ""),
                                       (1, "", "HTTP 500")]):
            self.assertEqual(self.client.issue_close_details("o/r", 620),
                             IssueClose(actor="bot", closed_at="2026-12-20T11:38:47Z"))

    def test_repo_owner_reads_the_owner_and_fails_empty(self):
        with patch.object(self.client, "_run", return_value=(0, "eeftychiou\n", "")) as run:
            self.assertEqual(self.client.repo_owner("eeftychiou/swarmly"), "eeftychiou")
            self.assertIn("repos/eeftychiou/swarmly", run.call_args[0][0])
        with patch.object(self.client, "_run", return_value=(1, "", "HTTP 404")):
            self.assertEqual(self.client.repo_owner("eeftychiou/swarmly"), "")

    def test_issue_reopen_actor_reads_the_last_reopened_login(self):
        out = "alice\n\nefty-swarm-bot\n"
        with patch.object(self.client, "_run", return_value=(0, out, "")) as run:
            self.assertEqual(self.client.issue_reopen_actor("o/r", 620), "efty-swarm-bot")
            self.assertIn("repos/o/r/issues/620/events", run.call_args[0][0])
        with patch.object(self.client, "_run", return_value=(1, "", "HTTP 404")):
            self.assertEqual(self.client.issue_reopen_actor("o/r", 620), "")

    def test_client_handles_gh_missing(self):
        with patch("shutil.which", return_value=None):
            code, out, err = self.client._run(["issue", "view", "1"])
            self.assertEqual(code, 127)
            self.assertIn("not found on PATH", err)
            self.assertIsNone(self.client.issue_view("repo", 1))
            self.assertIsNone(self.client.pr_view("repo", 1))
            with self.assertRaises(GitHubError):     # failure is not "no notifications"
                self.client.notifications()
            with self.assertRaises(GitHubError):     # nor "no tracking issues"
                self.client.issues_with_label("repo", "tracking")
            self.assertFalse(self.client.comment("repo", 1, "body"))
            self.assertIsNone(self.client.create_issue("repo", "t", "b"))
            self.assertFalse(self.client.mark_notification_read("1"))

    def test_client_handles_nonzero_exit(self):
        with patch.object(self.client, "_run", return_value=(1, "", "Could not resolve to an issue")):
            self.assertIsNone(self.client.issue_view("repo", 999))
            self.assertIsNone(self.client.pr_view("repo", 999))
            with self.assertRaises(GitHubError):     # failure is not "no notifications"
                self.client.notifications()
            with self.assertRaises(GitHubError):
                self.client.issues_with_label("repo", "tracking")
            self.assertFalse(self.client.comment("repo", 999, "hi"))
            self.assertIsNone(self.client.create_issue("repo", "t", "b"))
            self.assertFalse(self.client.mark_notification_read("999"))

    def test_client_handles_invalid_json(self):
        with patch.object(self.client, "_run", return_value=(0, "invalid-json-content", "")):
            self.assertIsNone(self.client.issue_view("repo", 1))
            self.assertIsNone(self.client.pr_view("repo", 1))
            with self.assertRaises(GitHubError):     # failure is not "no notifications"
                self.client.notifications()
            with self.assertRaises(GitHubError):
                self.client.issues_with_label("repo", "tracking")

    def test_client_injects_env_token(self):
        with patch.dict(os.environ, {"TEST_GH_TOKEN": "ghp_secrettoken123"}):
            env = self.client._env()
            self.assertEqual(env.get("GH_TOKEN"), "ghp_secrettoken123")
            self.assertEqual(env.get("NO_COLOR"), "1")

    def test_client_mark_notification_read(self):
        with patch.object(self.client, "_run", return_value=(0, "", "")) as mock_run:
            ok = self.client.mark_notification_read("thread-456")
            self.assertTrue(ok)
            mock_run.assert_called_once_with(["api", "-X", "PATCH", "/notifications/threads/thread-456"])


if __name__ == "__main__":
    unittest.main()


class TestGhOutputIsUtf8(unittest.TestCase):
    """Live: on Windows the gh output was decoded with the ANSI code page, so an issue body
    with a character outside it (byte 0x8f) killed the reader thread and /cleanup never
    answered. gh writes UTF-8, and that is how it is read."""

    def test_utf8_output_is_read_whole(self):
        import sys
        client = GitHubClient(token_env="TEST_GH_TOKEN", alias="Antigravity")
        script = ("import sys; sys.stdout.buffer.write("
                  "'{\"body\": \"round \u2192 done \u2713 \u008f\"}'.encode('utf-8'))")
        with patch("swarmly.github.client.shutil.which", return_value=sys.executable):
            code, out, err = client._run(["-c", script])
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["body"], "round \u2192 done \u2713 \u008f")
