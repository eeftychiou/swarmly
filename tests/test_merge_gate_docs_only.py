"""A docs-only PR is QA-satisfied without a QA pass (#539).

A PR whose changed files are all documentation (``docs/**``, markdown ``*.md`` and
``AGENTS.md``) could not merge without a QA pass nobody earned. On that diff only, QA is
waived and an explicit ``QA: n/a`` is accepted. Review, green CI, the security review and
admin approval for protected paths all still apply, and a code PR still needs a QA pass.
"""

from __future__ import annotations

import unittest

from swarmly.telegram import merge_gate as mg

HEAD = "95de3e0bc3af50ba13b6f3cf909c003e2519f40c"
THREE = {"Claudebot": ["coordinator", "reviewer", "qa-tester"],
         "Reasonix": ["developer", "reviewer"],
         "Codex": ["developer", "reviewer"]}


def review(head=HEAD, who="Reasonix", verdict="merge"):
    return {"body": f"Reviewed at {head[:7]}.\nVerdict: {verdict}.\n— {who}"}


def qa(said="pass", head=HEAD, who="Antigravity", extra=""):
    tail = f" {extra}" if extra else ""
    return {"body": f"Head {head[:7]}: QA.\nQA: {said}{tail}\n— {who}"}


def combined(who="Claudebot", head=HEAD):
    return {"body": (f"Reviewed at {head[:7]}.\nVerdict: merge.\n"
                     f"QA: pass at {head[:7]}.\n— {who}")}


def view(*comments, files=(), head=HEAD, ci="SUCCESS"):
    return {
        "headRefOid": head, "number": 547,
        "url": "https://github.com/eeftychiou/swarmly/pull/547",
        "files": [{"path": path} for path in files],
        "comments": list(comments),
        "statusCheckRollup": [{"name": "lint", "status": "COMPLETED",
                               "conclusion": ci}],
        "commits": [{"authors": [{"name": "DeepSeek"}]}],
    }


class DocsOnlyWaivesQA(unittest.TestCase):
    def test_a_docs_only_pr_needs_no_qa_pass(self):
        self.assertEqual(mg.evaluate(view(review(), files=["docs/guide.md"])), [])

    def test_every_docs_path_form_qualifies(self):
        for files in (["docs/ADOPT.md"], ["docs/internal/runbooks/agy-start.md"],
                      ["docs/diagram.png"], ["README.md"], ["CHANGELOG.md"],
                      ["AGENTS.md"], ["swarmly/telegram/guide/user-guide.md"],
                      ["examples/README.md"],
                      ["docs/telegram/PROTOCOL.md", "README.md", "AGENTS.md"]):
            with self.subTest(files=files):
                self.assertEqual(mg.evaluate(view(review(), files=files),
                                             protected_paths=[]), [])

    def test_an_empty_or_missing_file_list_is_not_docs_only(self):
        """Fail closed: absent files mean the gate cannot tell, so QA is still required."""
        empty = view(review(), files=[])
        self.assertEqual(mg.evaluate(empty), ["a QA pass"])
        absent = view(review())
        del absent["files"]
        self.assertEqual(mg.evaluate(absent), ["a QA pass"])

    def test_a_mixed_docs_and_code_diff_still_needs_qa(self):
        files = ["docs/guide.md", "swarmly/telegram/merge_gate.py"]
        self.assertEqual(mg.evaluate(view(review(), files=files)), ["a QA pass"])


class QANotApplicable(unittest.TestCase):
    def test_qa_na_is_accepted_on_a_docs_only_pr(self):
        for wording in ("n/a", "n/a — docs only", "n/a at 95de3e0", "N/A"):
            with self.subTest(wording=wording):
                comments = [review(), qa(wording)]
                self.assertEqual(mg.evaluate(view(*comments, files=["docs/x.md"])), [])

    def test_qa_na_is_not_accepted_on_a_code_pr(self):
        for files in (["swarmly/x.py"], ["docs/guide.md", "swarmly/x.py"]):
            with self.subTest(files=files):
                missing = mg.evaluate(view(review(), qa("n/a"), files=files))
                self.assertIn("a QA pass (QA: n/a only applies to a docs-only PR)", missing)

    def test_qa_na_cannot_withdraw_a_code_prs_qa_pass(self):
        comments = [review(), qa("pass"), qa("n/a")]
        missing = mg.evaluate(view(*comments, files=["swarmly/x.py"]))
        self.assertIn("a QA pass (QA: n/a only applies to a docs-only PR)", missing)

    def test_qa_fail_still_blocks_a_docs_only_pr(self):
        missing = mg.evaluate(view(review(), qa("fail"), files=["docs/x.md"]))
        self.assertEqual(missing, ["a QA pass (the latest says fail)"])


class DocsOnlyKeepsEveryOtherCheck(unittest.TestCase):
    def test_docs_only_still_needs_the_reviewers_merge_verdict(self):
        missing = mg.evaluate(view(files=["docs/x.md"]))
        self.assertEqual(missing, ["a reviewer's merge verdict"])
        self.assertEqual(mg.evaluate(view(review(verdict="fix-first"),
                                         files=["docs/x.md"])),
                         ["a reviewer's merge verdict (the latest says fix-first)"])

    def test_docs_only_still_needs_green_ci(self):
        missing = mg.evaluate(view(review(), files=["docs/x.md"], ci="FAILURE"))
        self.assertEqual(missing, ["green CI (it is red)"])

    def test_docs_only_keeps_protected_path_approval_and_security_review(self):
        files = ["AGENTS.md", "swarmly/telegram/roles/qa-tester.md"]
        missing = mg.evaluate(
            view(review(), files=files),
            protected_paths=["AGENTS.md", "swarmly/telegram/roles/**"],
            security_paths=["swarmly/telegram/roles/**"],
        )
        self.assertEqual([m for m in missing if m.startswith("a QA pass")], [])
        self.assertTrue(any(m.startswith("a security review") for m in missing), missing)
        self.assertTrue(any(m.startswith("admin approval for") for m in missing), missing)

    def test_docs_only_skips_reviewer_and_qa_separation(self):
        """#541 overlaps here: the QA half is waived, so there is no QA signer to separate."""
        single = {}
        missing = mg.evaluate(view(combined(), files=["docs/x.md"]),
                              eligible=THREE, single=single)
        self.assertEqual(missing, [])
        self.assertFalse(single.get("single_verifier"))

    def test_check_lets_a_docs_only_pr_through_without_qa(self):
        why = mg.check("gh", ["pr", "merge", "547"], {},
                       view=view(review(), files=["docs/x.md"]))
        self.assertIsNone(why)


if __name__ == "__main__":      # pragma: no cover
    unittest.main()
