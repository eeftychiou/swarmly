"""The merge gate counts verdicts and records only from accounts with repository access."""

import json
import subprocess
import unittest
from unittest import mock

from swarmly.telegram import merge_gate as gate

HEAD = "a" * 40
REVIEW = f"Verdict: merge at {HEAD}\n\n— Reasonix"
QA = f"QA: pass at {HEAD}\n\n— Antigravity"
FAIL = f"Verdict: fix-first at {HEAD}\n\n— Reasonix"
OUTSIDE = ("NONE", "CONTRIBUTOR", "FIRST_TIMER", "FIRST_TIME_CONTRIBUTOR", "MANNEQUIN", "", None)


def said(body, association="COLLABORATOR"):
    return {"author": {"login": "someone"}, "authorAssociation": association, "body": body}


def view(*comments):
    return {"headRefOid": HEAD, "number": 5, "isDraft": False, "files": [],
            "url": "https://github.com/o/r/pull/5",
            "commits": [{"authors": [{"name": "DeepSeek"}]}],
            "statusCheckRollup": [{"status": "COMPLETED", "conclusion": "SUCCESS"}],
            "comments": list(comments)}


class AccessTests(unittest.TestCase):
    def check(self, *comments):
        """Through the fetch path, as a real ``gh pr merge`` runs it."""
        done = subprocess.CompletedProcess([], 0, stdout=json.dumps(view(*comments)), stderr="")
        with mock.patch.object(gate.subprocess, "run", return_value=done):
            return gate.check("gh", ["pr", "merge", "5", "-R", "o/r"],
                              {"SWARMLY_ALIAS": "Claudebot"})

    def test_accounts_with_access_open_the_gate(self):
        for association in ("OWNER", "MEMBER", "COLLABORATOR"):
            self.assertIsNone(self.check(said(REVIEW, association), said(QA, association)))

    def test_other_accounts_do_not(self):
        for association in OUTSIDE:
            why = self.check(said(REVIEW, association), said(QA, association)) or ""
            self.assertIn("a reviewer's merge verdict", why, association)
            self.assertIn("a QA pass", why, association)
        self.assertIn("a QA pass", self.check(said(REVIEW), said(QA, "NONE")) or "")

    def test_a_fetched_comment_without_an_association_does_not_count(self):
        bare = [{"body": REVIEW}, {"body": QA}]
        self.assertIn("a QA pass", self.check(*bare) or "")

    def test_another_account_cannot_block_a_merge_either(self):
        self.assertIsNone(self.check(said(REVIEW), said(QA), said(FAIL, "NONE")))
        self.assertIn("fix-first", self.check(said(REVIEW), said(QA), said(FAIL)) or "")

    def test_records_count_only_from_accounts_with_access(self):
        standin = gate.qa_standin_record(HEAD, "Codex", repo="o/r", pr=5)
        roster = gate.eligibility_record(HEAD, {"codex": ["reviewer"]})
        for association, counts in (("COLLABORATOR", True), ("NONE", False)):
            seen = view(said(REVIEW), said(standin, association), said(roster, association))
            self.assertEqual(bool(gate.qa_standins_from_view(seen, HEAD)), counts)
            self.assertEqual(bool(gate.eligibility_from_view(seen, HEAD)), counts)


if __name__ == "__main__":
    unittest.main()
