"""W6 (#624): a verdict reviewed on an older head carries when the patch is unchanged.

Acceptance from #620 / ``docs/design/swarm-lessons.md`` §2 W6: the gate counts a signed
review/QA comment made at an older head only when the patch it reviewed is the same patch
now at the head -- and CI must still be green at the new head.  Fingerprints are supplied
per head (``patches``); a head with no recorded fingerprint never carries, so the failure
mode is a fresh review, never an unreviewed merge.

At the parent these are new-API reds (``evaluate()`` takes no ``patches`` yet); every
assertion below is the acceptance case, not a setup error.
"""

from __future__ import annotations

import unittest

from swarmly.telegram import merge_gate as mg

HEAD = "0636b79aa1b2c3d4e5f60718293a4b5c6d7e8f90"
OLD = "3bdc90111223344556677889900aabbccddeeff"
SAME = "sha256:patch-of-one-change"
OTHER = "sha256:patch-of-another-change"


def view(*comments, ci="SUCCESS", status="COMPLETED"):
    return {"headRefOid": HEAD,
            "statusCheckRollup": [{"name": "lint", "status": status, "conclusion": ci}],
            "comments": [{"body": body} for body in comments],
            "commits": [{"authors": [{"name": "Claudebot"}]}]}


def bodies(head=OLD):
    """A reviewer's merge verdict and a QA pass from separate non-author bots."""
    at = head[:7]
    return (f"Reviewed at {at}.\nVerdict: merge.\n— Antigravity",
            f"QA: pass at {at}.\n— Codex")


class VerdictCarryTests(unittest.TestCase):

    def test_a_verdict_carries_when_the_patch_is_unchanged(self):
        missing = mg.evaluate(view(*bodies()), patches={HEAD: SAME, OLD: SAME})
        self.assertEqual(missing, [])

    def test_a_verdict_does_not_carry_when_the_patch_changed(self):
        missing = mg.evaluate(view(*bodies()), patches={HEAD: SAME, OLD: OTHER})
        self.assertIn("a reviewer's merge verdict", missing)
        self.assertIn("a QA pass", missing)

    def test_a_head_with_no_recorded_patch_never_carries(self):
        """Fail closed: no fingerprint for the reviewed head is a fresh review, not a pass."""
        missing = mg.evaluate(view(*bodies()), patches={HEAD: SAME})
        self.assertIn("a reviewer's merge verdict", missing)
        self.assertIn("a QA pass", missing)

    def test_the_new_head_still_needs_its_own_green_ci(self):
        missing = mg.evaluate(view(*bodies(), ci="", status="IN_PROGRESS"),
                              patches={HEAD: SAME, OLD: SAME})
        self.assertEqual(missing, ["green CI (it is pending)"])

    def test_carry_does_not_rescue_an_unsigned_verdict(self):
        unsigned = (f"Reviewed at {OLD[:7]}.\nVerdict: merge.",
                    f"QA: pass at {OLD[:7]}.\n— Codex")
        missing = mg.evaluate(view(*unsigned), patches={HEAD: SAME, OLD: SAME})
        self.assertIn("a reviewer's merge verdict", missing)
        self.assertIn("unsigned", missing[-1])

    def test_carry_does_not_rescue_the_pr_authors_own_verdict(self):
        own = "Reviewed at 3bdc901. Verdict: merge. QA: pass.\n— Claudebot"
        missing = mg.evaluate(view(own), patches={HEAD: SAME, OLD: SAME})
        self.assertIn("a reviewer's merge verdict", missing)
        self.assertIn("own authors", missing[-1])

    def test_a_later_fix_first_on_the_old_patch_still_blocks_after_a_carry(self):
        fix = f"Reviewed at {OLD[:7]}.\nVerdict: fix-first.\n— Antigravity"
        comments = view(*bodies(), fix)
        missing = mg.evaluate(comments, patches={HEAD: SAME, OLD: SAME})
        self.assertEqual(missing, ["a reviewer's merge verdict (the latest says fix-first)"])


if __name__ == "__main__":
    unittest.main()
