"""A withheld QA is not a QA pass (#659).

The gate counted the words "not a QA pass" as a pass, so a PR whose only QA words were a
*withheld* verdict could merge. A negated mention in the same clause is now a non-pass; a
genuine pass still counts, and the latest comment at the head still wins.
"""

from __future__ import annotations

import unittest

from swarmly.telegram import merge_gate as mg

HEAD = "850bcdf553542579fe00fd1d9503976b81c44e71"
OLD = "7703ca832eff3be83c1926d0308e2f488f841aa0"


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


class NegatedQATests(unittest.TestCase):
    def test_not_a_qa_pass_does_not_count(self):
        body = comment("This is a code review verdict only, not a QA pass.")
        self.assertIn("a QA pass", mg.evaluate(view(body)))

    def test_the_other_withheld_wordings_do_not_count(self):
        for wording in ("No QA pass.",
                        "I did not mark QA pass.",
                        "QA: fail.",
                        "QA never passed on this head."):
            with self.subTest(wording=wording):
                missing = mg.evaluate(view(comment(wording)))
                self.assertTrue(any(part.startswith("a QA pass") for part in missing),
                                (wording, missing))

    def test_a_genuine_pass_still_counts(self):
        self.assertEqual(mg.evaluate(view(comment("QA: pass at 850bcdf."))), [])

    def test_a_negation_after_the_phrase_also_withholds_the_pass(self):
        """Review on #662: "QA pass was not given" is a withheld pass, not a pass."""
        for wording in ("QA pass was not given.",
                        "QA pass is never recorded on this head.",
                        "QA passed but the run was not signed off."):
            with self.subTest(wording=wording):
                missing = mg.evaluate(view(comment(wording)))
                self.assertIn("a QA pass", missing)

    def test_a_later_qualifier_does_not_turn_a_pass_into_a_withheld_one(self):
        """#667: the gate line stands on its own; a qualifier elsewhere does not withhold it."""
        for wording in ("QA: pass.\nNot sure about the rest.",
                        "QA: pass.\nNo blockers.",
                        "QA: pass.\nEverything is green."):
            with self.subTest(wording=wording):
                self.assertEqual(mg.evaluate(view(comment(wording))), [])

    def test_a_negation_in_an_earlier_clause_does_not_negate_a_real_pass(self):
        body = comment("Not sure about the earlier run.\nQA: pass at 850bcdf.")
        self.assertEqual(mg.evaluate(view(body)), [])

    def test_the_latest_comment_at_the_head_wins(self):
        missing = mg.evaluate(view(comment("QA: pass."), comment("not a QA pass.")))
        self.assertIn("a QA pass", missing)
        self.assertEqual(mg.evaluate(view(comment("not a QA pass."), comment("QA: pass."))), [])
        # ... and a later *postposed* negation withdraws one too.
        missing = mg.evaluate(view(comment("QA: pass."), comment("QA pass was not given.")))
        self.assertIn("a QA pass", missing)

    def test_a_negated_mention_does_not_hide_a_real_pass_in_the_same_comment(self):
        body = comment("Earlier I said not a QA pass.\nQA: pass at 850bcdf.")
        self.assertEqual(mg.evaluate(view(body)), [])

    def test_a_negated_mention_on_an_older_head_does_not_block_a_real_one(self):
        body = comment("QA: pass.")
        stale = comment("not a QA pass.", head=OLD)
        self.assertEqual(mg.evaluate(view(stale, body)), [])


if __name__ == "__main__":      # pragma: no cover
    unittest.main()
