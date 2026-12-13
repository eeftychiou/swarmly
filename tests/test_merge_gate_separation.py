"""Per-PR separation in the merge gate (#647).

The author may not give a verdict on its own PR, the merger may not be the author, and when
three or more eligible bots are up the review and QA must come from different bots. With
fewer, one bot may give both and the merge is marked *single verifier*. Eligibility is frozen
at the first verdict, so a peer going offline later cannot change the result.
"""

from __future__ import annotations

import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from swarmly.telegram import guard
from swarmly.telegram import merge_gate as mg

HEAD = "95de3e0bc3af50ba13b6f3cf909c003e2519f40c"
TWO = {"Claudebot": ["coordinator", "reviewer", "qa-tester"],
       "DeepSeek": ["developer"]}
THREE = {**TWO, "Codex": ["developer", "reviewer"]}


def verdict(body_head=HEAD, who="Claudebot", *, review=True, qa=True):
    lines = [f"Reviewed at {body_head[:7]}."]
    if review:
        lines.append("**Verdict: merge.**")
    if qa:
        lines.append(f"QA: pass at {body_head[:7]}.")
    lines.append(f"— {who}")
    return {"body": "\n".join(lines)}


def view(comments, *, authors=("DeepSeek",), files=None):
    return {
        "headRefOid": HEAD, "number": 547,
        "url": "https://github.com/eeftychiou/swarmly/pull/547",
        "files": list(files or []),
        "comments": list(comments),
        "statusCheckRollup": [{"name": "lint", "status": "COMPLETED",
                               "conclusion": "SUCCESS"}],
        "commits": [{"authors": [{"name": name} for name in authors]}],
    }


def write_json(path: Path, data) -> None:
    path.write_text(json.dumps(data), encoding="utf-8")


class EligibilityFileTests(unittest.TestCase):
    def env(self, tmp, bots):
        eligible = Path(tmp) / "eligible.json"
        write_json(eligible, {"bots": bots})
        return {"SWARMLY_ALIAS": "Claude",
                "SWARMLY_APPROVALS_FILE": str(Path(tmp) / "missing.json"),
                "SWARMLY_MERGE_ELIGIBLE_FILE": str(eligible),
                "SWARMLY_MERGE_PATCH_FILE": str(Path(tmp) / "merge-patches.json")}

    def test_freeze_takes_the_first_snapshot_only(self):
        with TemporaryDirectory() as tmp:
            env = self.env(tmp, THREE)
            self.assertEqual(set(mg.load_eligibility(env)), set(THREE))
            self.assertTrue(mg.freeze_eligibility(env, HEAD))
            frozen = mg.frozen_eligibility(env, HEAD)
            self.assertEqual(set(frozen), set(THREE))
            write_json(Path(env["SWARMLY_MERGE_ELIGIBLE_FILE"]), {"bots": TWO})
            self.assertFalse(mg.freeze_eligibility(env, HEAD))   # first verdict wins
            self.assertEqual(set(mg.frozen_eligibility(env, HEAD)), set(THREE))

    def test_a_missing_file_is_unknown_not_nobody(self):
        env = {"SWARMLY_APPROVALS_FILE": "/nonexistent/approvals.json"}
        self.assertEqual(mg.load_eligibility(env), {})


class SeparationTests(unittest.TestCase):
    def env(self, tmp, bots):
        eligible = Path(tmp) / "eligible.json"
        write_json(eligible, {"bots": bots})
        return {"SWARMLY_ALIAS": "Claude",
                "SWARMLY_APPROVALS_FILE": str(Path(tmp) / "missing.json"),
                "SWARMLY_MERGE_ELIGIBLE_FILE": str(eligible),
                "SWARMLY_MERGE_PATCH_FILE": str(Path(tmp) / "merge-patches.json")}

    def test_three_eligible_bots_refuse_one_bot_as_reviewer_and_qa(self):
        with TemporaryDirectory() as tmp:
            env = self.env(tmp, THREE)
            why = mg.check("gh", ["pr", "merge", "547"], env,
                           view=view([verdict()]))
            self.assertIsNotNone(why)
            self.assertIn("a reviewer and a QA from different bots", why)

    def test_two_bots_may_share_and_the_merge_is_single_verifier(self):
        with TemporaryDirectory() as tmp:
            env = self.env(tmp, TWO)
            outcome = {}
            why = mg.check("gh", ["pr", "merge", "547"], env,
                           view=view([verdict()]), outcome=outcome)
            self.assertIsNone(why)
            self.assertTrue(outcome.get("single_verifier"))
            self.assertEqual(outcome.get("who"), "Claudebot")

    def test_a_peer_offline_after_the_first_verdict_does_not_change_the_result(self):
        with TemporaryDirectory() as tmp:
            env = self.env(tmp, TWO)                 # live: two bots now
            write_json(Path(env["SWARMLY_MERGE_PATCH_FILE"]),
                       {"eligibility": {HEAD.lower(): {"bots": THREE}}})
            why = mg.check("gh", ["pr", "merge", "547"], env,
                           view=view([verdict()]))
            self.assertIsNotNone(why)                # frozen at three: still two verifiers
            self.assertIn("different bots", why)

            # The other direction: frozen at two, three up now -> still single verifier.
            env = self.env(tmp, THREE)
            write_json(Path(env["SWARMLY_MERGE_PATCH_FILE"]),
                       {"eligibility": {HEAD.lower(): {"bots": TWO}}})
            outcome = {}
            self.assertIsNone(mg.check("gh", ["pr", "merge", "547"], env,
                                       view=view([verdict()]), outcome=outcome))
            self.assertTrue(outcome.get("single_verifier"))

    def test_the_authors_own_verdict_is_not_counted(self):
        with TemporaryDirectory() as tmp:
            env = self.env(tmp, THREE)
            missing = mg.evaluate(view([verdict(who="DeepSeek")]), eligible=THREE)
            self.assertIn("a reviewer's merge verdict", missing)
            self.assertIn("a QA pass", missing)
            self.assertTrue(any("own authors" in item for item in missing), missing)

    def test_the_merger_may_not_be_the_author(self):
        with TemporaryDirectory() as tmp:
            env = self.env(tmp, THREE)
            missing = mg.evaluate(view([verdict(who="Claudebot")]), alias="DeepSeek",
                                  eligible=THREE)
            self.assertIn("a coordinator other than the PR's author (DeepSeek)", missing)

    def test_a_shared_reviewer_and_qa_is_allowed_without_a_snapshot(self):
        """No snapshot means unknown: the gate keeps its old behaviour, it does not guess."""
        single = {}
        missing = mg.evaluate(view([verdict()]), single=single)
        self.assertEqual(missing, [])
        self.assertFalse(single.get("single_verifier"))


class MergeLineTests(unittest.TestCase):
    def test_the_merge_line_says_single_verifier(self):
        line = guard.attribution("Claude", 2, "abc1234", single_verifier="Claudebot")
        self.assertIn("Merged by Claude", line)
        self.assertIn("single verifier (Claudebot: review + QA)", line)

    def test_the_guard_freezes_on_a_verdict_comment(self):
        with TemporaryDirectory() as tmp:
            eligible = Path(tmp) / "eligible.json"
            write_json(eligible, {"bots": THREE})
            real = Path(tmp) / "gh"
            real.write_text("", encoding="utf-8")
            env = {"SWARMLY_ALIAS": "Claude",
                   "SWARMLY_REAL_GH": str(real),
                   "SWARMLY_APPROVALS_FILE": str(Path(tmp) / "missing.json"),
                   "SWARMLY_MERGE_ELIGIBLE_FILE": str(eligible),
                   "SWARMLY_MERGE_PATCH_FILE": str(Path(tmp) / "merge-patches.json")}
            body = verdict()["body"]
            with mock.patch.dict(os.environ, env), \
                    mock.patch.object(guard.subprocess, "call", return_value=0):
                self.assertEqual(guard.main(["gh", "pr", "comment", "547",
                                             "--body", body]), 0)
            self.assertEqual(set(mg.frozen_eligibility(env, HEAD)), set(THREE))


if __name__ == "__main__":      # pragma: no cover
    unittest.main()
