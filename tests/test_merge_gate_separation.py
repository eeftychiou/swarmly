"""Per-PR separation in the merge gate (#647, #541).

The author may not give a verdict on its own PR, the merger may not be the author, and one
bot may give both review and QA only when the transport posted a stand-in declaration on the
PR bound to its repo, head and alias, with a readable eligibility snapshot (#541). That merge
is marked *single verifier*. Eligibility and the declaration are frozen on the PR at the
first verdict, so a peer going offline later cannot change the result and the reviewer's bot
and the merger's bot read the same records.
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
OLD = "a" * 40
TWO = {"Claudebot": ["coordinator", "reviewer", "qa-tester"],
       "DeepSeek": ["developer"]}
THREE = {"Claudebot": ["coordinator", "reviewer", "qa-tester"],
         "DeepSeek": ["developer", "reviewer"],
         "Codex": ["developer", "reviewer"]}


def verdict(body_head=HEAD, who="Claudebot", *, review=True, qa=True):
    lines = [f"Reviewed at {body_head[:7]}."]
    if review:
        lines.append("**Verdict: merge.**")
    if qa:
        lines.append(f"QA: pass at {body_head[:7]}.")
    lines.append(f"— {who}")
    return {"body": "\n".join(lines)}


def declaration(head=HEAD, alias="Claudebot", *, repo="eeftychiou/swarmly", pr=547):
    payload = {"alias": alias, "covers": [], "head": head, "pr": pr,
               "reason": "stand-in", "repo": repo}
    return {"body": ("<!-- swarmly-qa-standin: " + json.dumps(payload, sort_keys=True)
                     + " -->\nQA stand-in declaration for this PR and head.")}


def view(comments, *, authors=("Antigravity",), files=None):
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


class EligibilityRecordTests(unittest.TestCase):
    def test_the_record_round_trips_and_the_first_one_wins(self):
        first = mg.eligibility_record(HEAD, THREE)
        second = mg.eligibility_record(HEAD, TWO)
        rows = {"comments": [verdict(), {"body": first}, {"body": second}]}
        self.assertEqual(set(mg.eligibility_from_view(rows, HEAD, authors=())), set(THREE))
        self.assertEqual(mg.eligibility_from_view(rows, OLD, authors=()), {})

    def test_the_head_is_anchored_on_the_pr_not_a_comment_id(self):
        body = "Re-review after issuecomment-7674459051, head 95de3e0: Verdict: merge"
        self.assertEqual(mg.head_in_body(body, HEAD), "95de3e0")
        self.assertEqual(mg.head_in_body("issuecomment-7674459051 only", HEAD), "")

    def test_a_missing_file_is_unknown_not_nobody(self):
        env = {"SWARMLY_APPROVALS_FILE": "/nonexistent/approvals.json"}
        self.assertEqual(mg.load_eligibility(env), {})


class SeparationTests(unittest.TestCase):
    def env(self, folder, bots):
        folder.mkdir(parents=True, exist_ok=True)
        eligible = folder / "eligible.json"
        write_json(eligible, {"bots": bots})
        return {"SWARMLY_ALIAS": "Claude",
                "SWARMLY_APPROVALS_FILE": str(folder / "missing.json"),
                "SWARMLY_MERGE_ELIGIBLE_FILE": str(eligible),
                "SWARMLY_MERGE_PATCH_FILE": str(folder / "merge-patches.json")}

    def test_three_eligible_role_holders_refuse_one_bot_as_reviewer_and_qa(self):
        with TemporaryDirectory() as tmp:
            env = self.env(Path(tmp) / "merger", THREE)
            why = mg.check("gh", ["pr", "merge", "547"], env,
                           view=view([verdict()]))
            self.assertIsNotNone(why)
            self.assertIn("a reviewer and a QA from different bots", why)

    def test_a_declared_standin_with_two_bots_merges_marked_single_verifier(self):
        with TemporaryDirectory() as tmp:
            env = self.env(Path(tmp) / "merger", TWO)
            outcome = {}
            why = mg.check("gh", ["pr", "merge", "547"], env,
                           view=view([verdict(), declaration()]), outcome=outcome)
            self.assertIsNone(why)
            self.assertTrue(outcome.get("single_verifier"))
            self.assertEqual(outcome.get("who"), "Claudebot")

    def test_a_peer_offline_after_the_first_verdict_does_not_change_the_result(self):
        with TemporaryDirectory() as tmp:
            # The reviewer's bot froze THREE and declared the stand-in on the PR; the
            # merger's bot now sees TWO live: the PR records decide, so it still merges.
            record = mg.eligibility_record(HEAD, THREE)
            pr_view = view([verdict(), {"body": record}, declaration()])
            env = self.env(Path(tmp) / "merger", TWO)
            outcome = {}
            self.assertIsNone(mg.check("gh", ["pr", "merge", "547"], env,
                                       view=pr_view, outcome=outcome))
            self.assertTrue(outcome.get("single_verifier"))

            # The other direction: frozen at TWO, three live now -> still single verifier.
            record = mg.eligibility_record(HEAD, TWO)
            pr_view = view([verdict(), {"body": record}, declaration()])
            env = self.env(Path(tmp) / "merger2", THREE)
            outcome = {}
            self.assertIsNone(mg.check("gh", ["pr", "merge", "547"], env,
                                       view=pr_view, outcome=outcome))
            self.assertTrue(outcome.get("single_verifier"))

    def test_a_malformed_record_does_not_crash_the_gate(self):
        with TemporaryDirectory() as tmp:
            env = self.env(Path(tmp) / "merger", THREE)
            bad = view([verdict(), {"body": "<!-- swarmly-eligibility: [] -->"}])
            why = mg.check("gh", ["pr", "merge", "547"], env, view=bad)
            self.assertIsNotNone(why)
            self.assertIn("different bots", why)      # live file, not a traceback

    def test_a_record_posted_before_any_review_does_not_win(self):
        with TemporaryDirectory() as tmp:
            env = self.env(Path(tmp) / "merger", THREE)
            early = mg.eligibility_record(HEAD, TWO)
            pr_view = view([{"body": early}, verdict()])
            why = mg.check("gh", ["pr", "merge", "547"], env, view=pr_view)
            self.assertIsNotNone(why)                 # ignored; live THREE still refuses
            self.assertIn("different bots", why)

    def test_a_developer_only_bot_is_not_eligible_to_verify(self):
        """Role-blind the count is three; only one is a verifying role-holder -> single."""
        bots = {"Claudebot": ["reviewer", "qa-tester"],
                "DeepSeek": ["developer"], "Codex": ["developer"]}
        single = {}
        missing = mg.evaluate(view([verdict(), declaration()]), eligible=bots,
                              single=single)
        self.assertEqual(missing, [])
        self.assertTrue(single.get("single_verifier"))

    def test_the_author_is_not_counted_as_an_eligible_verifier(self):
        """Three role-holders, one is the PR author: only two may verify -> single."""
        bots = {"Claudebot": ["reviewer"], "DeepSeek": ["reviewer"],
                "Codex": ["reviewer"]}
        single = {}
        missing = mg.evaluate(view([verdict(), declaration()], authors=("DeepSeek",)),
                              eligible=bots, single=single)
        self.assertEqual(missing, [])
        self.assertTrue(single.get("single_verifier"))

    def test_the_authors_own_verdict_is_not_counted(self):
        with TemporaryDirectory() as tmp:
            env = self.env(Path(tmp) / "merger", THREE)
            missing = mg.evaluate(view([verdict(who="DeepSeek")], authors=("DeepSeek",)),
                                  eligible=THREE)
            self.assertIn("a reviewer's merge verdict", missing)
            self.assertIn("a QA pass", missing)
            self.assertTrue(any("own authors" in item for item in missing), missing)

    def test_the_merger_may_not_be_the_author(self):
        with TemporaryDirectory() as tmp:
            env = self.env(Path(tmp) / "merger", THREE)
            missing = mg.evaluate(view([verdict(who="Claudebot")], authors=("DeepSeek",)),
                                  alias="DeepSeek", eligible=THREE)
            self.assertIn("a coordinator other than the PR's author (DeepSeek)", missing)

    def test_a_shared_reviewer_and_qa_without_a_snapshot_fails_closed(self):
        """No snapshot and no declaration: #541 fails closed instead of guessing."""
        missing = mg.evaluate(view([verdict()]))
        self.assertTrue(any("different bots" in item for item in missing), missing)


class MergeLineTests(unittest.TestCase):
    def test_the_merge_line_says_single_verifier(self):
        line = guard.attribution("Claude", 2, "abc1234", single_verifier="Claudebot")
        self.assertIn("Merged by Claude", line)
        self.assertIn("single verifier (Claudebot: review + QA)", line)

    def test_prepare_keeps_the_approvals_default_when_eligible_is_set(self):
        with TemporaryDirectory() as tmp:
            env = guard.prepare(Path(tmp) / "guard", "developer", {}, alias="probe",
                                approvals="", eligible=str(Path(tmp) / "eligible.json"))
        self.assertIn("SWARMLY_APPROVALS_FILE", env)
        self.assertEqual(env["SWARMLY_MERGE_ELIGIBLE_FILE"], str(Path(tmp) / "eligible.json"))

    def test_the_guard_posts_the_record_on_a_verdict_comment(self):
        with TemporaryDirectory() as tmp:
            eligible = Path(tmp) / "eligible.json"
            write_json(eligible, {"bots": THREE})
            real_gh = Path(tmp) / "gh"
            real_gh.write_text("", encoding="utf-8")
            env = {"SWARMLY_ALIAS": "Claude", "SWARMLY_REAL_GH": str(real_gh),
                   "SWARMLY_MERGE_ELIGIBLE_FILE": str(eligible)}
            calls = []

            def fake_run(argv):
                calls.append(list(argv))
                if "view" in argv:
                    return 0, json.dumps({"headRefOid": HEAD, "comments": []})
                return 0, ""

            with mock.patch.dict(os.environ, env), \
                    mock.patch.object(guard, "_gh_run", side_effect=fake_run), \
                    mock.patch.object(guard.subprocess, "call", return_value=0):
                self.assertEqual(guard.main(["gh", "pr", "comment", "547",
                                             "--body", verdict()["body"]]), 0)
            posts = [row for row in calls if "comment" in row and "--body" in row]
            self.assertTrue(posts, calls)
            body = posts[-1][posts[-1].index("--body") + 1]
            self.assertIn(mg.ELIGIBLE_MARKER, body)
            frozen = mg.eligibility_from_view(
                {"comments": [verdict(), {"body": body}]}, HEAD)
            self.assertEqual(set(frozen), set(THREE))


if __name__ == "__main__":      # pragma: no cover
    unittest.main()
