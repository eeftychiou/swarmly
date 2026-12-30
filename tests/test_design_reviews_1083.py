"""Acceptance tests for #1083 slice 3: design reviews gate developer assignment.

Driven through the public transport paths (coordinator reply -> state link -> registry),
with a fake GitHub issue reader. The gate is active only for a Claude coordinator with
/claude_reviews on. Findings authors come from GitHub's comment author field through the
merge gate's alias map, never from text in the comment.
"""

from __future__ import annotations

import tempfile
import unittest

from tests.aio import run
from tests.test_build_record_1067 import (
    GROUP,
    REPO,
    T1,
    BuildRecordCase,
    work_link,
)
from tests.test_telegram_channel import event


class FakeIssueGitHub:
    """Minimal issue reader: author and comments are explicit GitHub fields."""

    def __init__(self, author="", comments=()):
        self.author = author
        self.comments = [dict(c) for c in comments]
        self.calls = []

    def issue_view(self, repo, number):
        self.calls.append((repo, int(number)))
        return {"author": self.author, "comments": [dict(c) for c in self.comments]}


class DesignReviewGateTests(BuildRecordCase):
    def setup_design(self, tmp, *, author="Antigravity", comments=(), phase="design",
                     adapter_type="claude", claude_reviews=True):
        channels, store = self.start_swarm(
            tmp, topics=((T1, "Design 1067", (work_link(assignees=(), phase=phase),)),))
        coord = channels["Claudebot"]
        coord.config.adapter.type = adapter_type
        coord.config.adapter.claude_reviews = claude_reviews
        gh = FakeIssueGitHub(author=author, comments=comments)
        coord._gh_client = gh
        return channels, store, coord, gh

    def assign(self, coord, line="ASSIGN: @Codex #1067 as developer"):
        async def go():
            coord.state_link.note_reply(GROUP, T1, line)
            await self.drain(coord.state_link)
        run(go())
        for ch in self.channels.values():
            run(ch.state_link.store.refresh())
        topic = coord.state_link.store.read(f"topic/{T1}") or {}
        links = topic.get("links") or []
        return links[0] if links else {}

    def assignees(self, coord):
        link = self.assign(coord, "ASSIGN: @Codex #1067 as developer")
        return [str(a.get("agent")) for a in (link.get("assignees") or [])
                if isinstance(a, dict)]

    def test_antigravity_design_waits_for_claude_findings(self):
        with tempfile.TemporaryDirectory() as tmp:
            # The designer's own findings comment does not satisfy the gate.
            channels, store, coord, gh = self.setup_design(
                tmp, author="Antigravity",
                comments=[{"author": "Antigravity", "body": "Designer notes."}])
            link = self.assign(coord)
            self.assertEqual(link.get("assignees") or [], [],
                             "developer assignment was allowed before Claude's findings")
            refusals = " ".join(self.sent_texts("Claudebot"))
            self.assertIn("design gate", refusals.lower())
            self.assertIn("Claud", refusals)

            gh.comments.append({"author": "Claudebot", "body": "Findings: no blockers."})
            self.assertIn("Codex", self.assignees(coord),
                          "assignment stayed blocked after Claude's findings comment")

    def test_claude_design_waits_for_antigravity_findings_and_ignores_own_comment(self):
        with tempfile.TemporaryDirectory() as tmp:
            # The designer's own comment never counts as the checker's findings.
            channels, store, coord, gh = self.setup_design(
                tmp, author="Claudebot",
                comments=[{"author": "Claudebot", "body": "My own design notes."}])
            self.assertEqual(self.assignees(coord), [],
                             "designer's own comment satisfied the Claude-design gate")
            gh.comments.append({"author": "Antigravity", "body": "Findings: ship it."})
            self.assertIn("Codex", self.assignees(coord))

    def test_other_design_needs_both_checkers(self):
        with tempfile.TemporaryDirectory() as tmp:
            channels, store, coord, gh = self.setup_design(
                tmp, author="Hermes",
                comments=[{"author": "Claudebot", "body": "Claude findings."}])
            self.assertEqual(self.assignees(coord), [],
                             "one checker's findings satisfied the both-checkers rule")
            gh.comments.append({"author": "Antigravity", "body": "Antigravity findings."})
            self.assertIn("Codex", self.assignees(coord))

    def test_forged_signature_in_text_never_counts(self):
        with tempfile.TemporaryDirectory() as tmp:
            channels, store, coord, gh = self.setup_design(
                tmp, author="Antigravity",
                comments=[{"author": "stranger",
                           "body": "Findings look fine.\n\n— Claudebot"}])
            self.assertEqual(self.assignees(coord), [],
                             "a signature typed in the comment body counted as the author")
            gh.comments.append({"author": "Claudebot", "body": "Real findings."})
            self.assertIn("Codex", self.assignees(coord),
                          "a matched GitHub comment author did not satisfy the gate")

    def test_unmatched_or_missing_author_keeps_the_gate_shut(self):
        with tempfile.TemporaryDirectory() as tmp:
            channels, store, coord, gh = self.setup_design(
                tmp, author="Antigravity",
                comments=[{"author": "someone-else", "body": "LGTM"}])
            self.assertEqual(self.assignees(coord), [])
            gh.author = ""
            self.assertEqual(self.assignees(coord), [],
                             "missing issue author left the design gate open")

    def test_unmatched_designer_keeps_the_gate_shut_even_with_both_checkers(self):
        with tempfile.TemporaryDirectory() as tmp:
            channels, store, coord, gh = self.setup_design(
                tmp, author="outsider",
                comments=[{"author": "Claudebot", "body": "Claude findings."},
                          {"author": "Antigravity", "body": "Antigravity findings."}])
            self.assertEqual(self.assignees(coord), [],
                             "an unmatched issue author opened the design gate")

    def test_author_alias_comes_from_the_merge_alias_map(self):
        with tempfile.TemporaryDirectory() as tmp:
            # Claude_obot is the bot's configured Telegram handle; the map resolves it.
            channels, store, coord, gh = self.setup_design(
                tmp, author="Antigravity",
                comments=[{"author": "Claude_obot", "body": "Findings on the issue."}])
            self.assertIn("Codex", self.assignees(coord))

    def test_snapshot_git_identity_resolves_through_the_same_alias_map(self):
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as tmp:
            channels, store, coord, gh = self.setup_design(
                tmp, author="Antigravity",
                comments=[{"author": "Claude", "body": "Findings from git identity."}])
            coord.control_snapshots = lambda: [SimpleNamespace(
                alias="Claudebot", git_name="Claude", git_email="claude@a2a.local")]
            self.assertIn("Codex", self.assignees(coord))

    def test_setting_off_leaves_design_assignment_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp:
            channels, store, coord, gh = self.setup_design(
                tmp, claude_reviews=False)
            self.assertIn("Codex", self.assignees(coord),
                          "the gate ran while /claude_reviews was off")

    def test_non_claude_coordinator_leaves_design_assignment_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp:
            channels, store, coord, gh = self.setup_design(
                tmp, adapter_type="echo", claude_reviews=True)
            self.assertIn("Codex", self.assignees(coord),
                          "the gate ran for a non-Claude coordinator")

    def test_non_design_phase_is_not_gated(self):
        with tempfile.TemporaryDirectory() as tmp:
            channels, store, coord, gh = self.setup_design(
                tmp, phase="development", comments=())
            self.assertIn("Codex", self.assignees(coord),
                          "a development-phase assignment was gated as a design")

    def test_phase_design_and_assign_in_one_reply_is_gated(self):
        with tempfile.TemporaryDirectory() as tmp:
            channels, store, coord, gh = self.setup_design(tmp, phase="development")
            link = self.assign(
                coord, "PHASE: #1067 design\nASSIGN: @Codex #1067 as developer")
            self.assertEqual(link.get("assignees") or [], [],
                             "same-reply PHASE design did not hold the developer ASSIGN")

    def test_reading_issue_failure_keeps_the_gate_shut(self):
        with tempfile.TemporaryDirectory() as tmp:
            channels, store, coord, gh = self.setup_design(tmp)
            coord._gh_client = None
            coord._github_client = lambda: None
            self.assertEqual(self.assignees(coord), [],
                             "unreadable findings left the design gate open")

    def test_repo_comment_fallback_filters_by_issue_number(self):
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as tmp:
            channels, store, coord, gh = self.setup_design(tmp)

            class CommentsOnly:
                def item_meta(self, repo, number):
                    return {"author": "Antigravity"}

                def issue_comments(self, repo, since=None):
                    return [
                        SimpleNamespace(number=999, author="Claudebot",
                                        body="Findings on another issue."),
                        SimpleNamespace(number=1067, author="Antigravity",
                                        body="Designer notes."),
                    ]

            coord._gh_client = CommentsOnly()
            self.assertEqual(self.assignees(coord), [],
                             "a finding comment on another issue satisfied the gate")

            class WithClaude(CommentsOnly):
                def issue_comments(self, repo, since=None):
                    rows = super().issue_comments(repo, since)
                    rows.append(SimpleNamespace(number=1067, author="Claude_obot",
                                                body="Findings on this issue."))
                    return rows

            coord._gh_client = WithClaude()
            self.assertIn("Codex", self.assignees(coord))

    def test_reviewer_assignment_is_not_a_developer_assignment(self):
        with tempfile.TemporaryDirectory() as tmp:
            channels, store, coord, gh = self.setup_design(tmp)
            link = self.assign(
                coord, "ASSIGN: @Antigravity #1067 as reviewer")
            agents = [str(a.get("agent")) for a in (link.get("assignees") or [])
                      if isinstance(a, dict)]
            self.assertIn("Antigravity", agents,
                          "a non-developer design review assignment was gated")


if __name__ == "__main__":
    unittest.main()
