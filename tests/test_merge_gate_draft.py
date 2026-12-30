"""A draft PR cannot pass the merge gate (#542).

The gate read verdicts and CI but never the PR's draft state, so a draft PR with a merge
verdict, a QA pass and green CI would merge. A draft is now refused with its own reason, and
the ``gh pr view`` query asks for ``isDraft``. An absent field means not-draft so older views
and fixtures stay valid.
"""

from __future__ import annotations

import json
import subprocess
import unittest
from unittest import mock

from swarmly.telegram import merge_gate as mg

HEAD = "95de3e0bc3af50ba13b6f3cf909c003e2519f40c"
REASON = "a non-draft PR (it is still a draft)"


def comments():
    """A reviewer's merge verdict and a QA pass from separate non-author bots."""
    return [f"Reviewed at {HEAD[:7]}.\n**Verdict: merge.**\n— Reasonix",
            f"QA: pass at {HEAD[:7]}.\n— Codex"]


def view(*, draft=None):
    out = {
        "headRefOid": HEAD, "number": 547,
        "url": "https://github.com/eeftychiou/swarmly/pull/547",
        "comments": [{"authorAssociation": "COLLABORATOR", "body": body} for body in comments()],
        "statusCheckRollup": [{"name": "lint", "status": "COMPLETED",
                               "conclusion": "SUCCESS"}],
        "commits": [{"authors": [{"name": "DeepSeek"}]}],
    }
    if draft is not None:
        out["isDraft"] = draft
    return out


class DraftGateTests(unittest.TestCase):
    def test_a_draft_pr_is_refused_with_a_clear_reason(self):
        missing = mg.evaluate(view(draft=True))
        self.assertIn(REASON, missing)
        self.assertEqual(missing, [REASON])

    def test_a_ready_pr_passes(self):
        self.assertEqual(mg.evaluate(view(draft=False)), [])

    def test_an_absent_is_draft_field_is_not_a_draft(self):
        self.assertEqual(mg.evaluate(view()), [])

    def test_check_refuses_a_draft_pr(self):
        why = mg.check("gh", ["pr", "merge", "547"], {}, view=view(draft=True))
        self.assertIsNotNone(why)
        self.assertIn(REASON, why)

    def test_check_asks_gh_for_is_draft(self):
        captured = {}

        def fake_run(argv, **kwargs):
            captured["argv"] = list(argv)
            return subprocess.CompletedProcess(
                argv, 0, json.dumps(view(draft=False)), "")

        with mock.patch.object(mg.subprocess, "run", side_effect=fake_run):
            why = mg.check("gh", ["pr", "merge", "547"], {})
        self.assertIsNone(why)
        self.assertIn("isDraft", captured["argv"][captured["argv"].index("--json") + 1])


if __name__ == "__main__":      # pragma: no cover
    unittest.main()
