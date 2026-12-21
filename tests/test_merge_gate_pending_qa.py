"""A pending QA pass is not a QA pass (#667).

The gate counted the words "awaiting a QA pass" as a pass, so a comment saying QA was still
pending opened it with no QA at all. QA now counts only as the gate's own line: ``QA: pass``
(optionally naming the head), never a mention inside prose.
"""

from __future__ import annotations

import unittest

from swarmly.telegram import merge_gate as mg

HEAD = "850bcdf553542579fe00fd1d9503976b81c44e71"
OLD = "7703ca832eff3be83c1926d0308e2f488f841aa0"

#: The five phrasings #667 names: each says QA has *not* passed yet.
PENDING = ("Awaiting CI before QA pass.",
           "Requesting QA pass from Codex.",
           "QA pass will follow once CI is green.",
           "QA: pass pending CI.",
           "Waiting on a QA pass.")


def view(*comments):
    flat = []
    for item in comments:
        flat.extend(item if isinstance(item, (list, tuple)) else [item])
    return {"headRefOid": HEAD,
            "statusCheckRollup": [{"name": "lint", "status": "COMPLETED",
                                   "conclusion": "SUCCESS"}],
            "comments": [{"body": body} for body in flat],
            "commits": [{"authors": [{"name": "Claudebot"}]}]}


def comment(qa="QA: pass.", head=HEAD, signed=True):
    """A reviewer's merge verdict plus the QA wording under test, from separate bots."""
    review_tail = "\n— Reasonix" if signed else ""
    qa_tail = "\n— Codex" if signed else ""
    return [f"Reviewed at {head[:7]}.\nVerdict: merge.{review_tail}",
            f"Reviewed at {head[:7]}.\n{qa}{qa_tail}"]


class PendingQAIsNotAPass(unittest.TestCase):
    def test_each_pending_phrasing_leaves_the_gate_closed(self):
        for wording in PENDING:
            with self.subTest(wording=wording):
                missing = mg.evaluate(view(comment(wording)))
                self.assertIn("a QA pass", missing, (wording, missing))

    def test_a_pending_statement_withdraws_an_earlier_pass(self):
        """The latest QA statement wins: "still pending" after a pass is not a pass."""
        missing = mg.evaluate(view(comment("QA: pass at 850bcdf."),
                                   comment("Awaiting CI before QA pass.")))
        self.assertIn("a QA pass", missing)

    def test_a_pending_statement_after_a_pass_in_the_same_comment_withdraws_it(self):
        """Review of #671: one comment's last QA statement decides, not its first pass line."""
        body = comment("QA: pass at 850bcdf.\nAwaiting CI before QA pass.")
        self.assertIn("a QA pass", mg.evaluate(view(body)))

    def test_a_pass_after_a_pending_or_failed_statement_in_one_comment_wins(self):
        for wording in ("Awaiting CI before QA pass.\nQA: pass at 850bcdf.",
                        "QA: fail.\nQA: pass at 850bcdf."):
            with self.subTest(wording=wording):
                self.assertEqual(mg.evaluate(view(comment(wording))), [])


class TheGatesOwnLine(unittest.TestCase):
    """Positive controls: the canonical line still opens the gate."""

    def test_qa_pass_on_its_own_line_opens_the_gate(self):
        self.assertEqual(mg.evaluate(view(comment("QA: pass at 850bcdf."))), [])

    def test_the_head_is_optional_and_bold_still_counts(self):
        for wording in ("QA: pass.", "**QA: pass at 850bcdf.**", "QA: pass"):
            with self.subTest(wording=wording):
                self.assertEqual(mg.evaluate(view(comment(wording))), [])

    def test_the_latest_pass_still_wins(self):
        self.assertEqual(mg.evaluate(view(comment("QA: fail."),
                                          comment("QA: pass at 850bcdf."))), [])

    def test_a_new_head_still_voids_it(self):
        missing = mg.evaluate(view(comment("QA: pass at 7703ca8.", head=OLD)))
        self.assertIn("a QA pass", missing)
        self.assertIn("a reviewer's merge verdict", missing)

    def test_a_mention_inside_prose_is_not_the_gate_line(self):
        """#667: the words in a sentence are not the statement the gate reads."""
        for wording in ("Reviewed; not sure, but QA: pass at 850bcdf.",
                        "QA: pass with no blockers.",
                        "QA: pass — 368 passed."):
            with self.subTest(wording=wording):
                missing = mg.evaluate(view(comment(wording)))
                self.assertIn("a QA pass", missing, (wording, missing))


if __name__ == "__main__":      # pragma: no cover
    unittest.main()
