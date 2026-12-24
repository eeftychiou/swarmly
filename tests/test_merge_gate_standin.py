"""Declared QA stand-ins in the merge gate (#541).

#647 records the signer of each verdict and refuses one signer for both halves only when
three or more eligible role-holders are up. #541 closes the remaining gap: a QA pass from
the merge verdict's signer counts only when the transport has a stand-in declaration bound
to repo#PR + head + alias (never the PR author). No readable declaration, a malformed one,
one for another PR/head/alias, or one with no readable eligibility snapshot fails closed.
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
OTHER = "a" * 40
REPO = "eeftychiou/swarmly"
PR = 547
MARKER = "<!-- swarmly-qa-standin:"
END = "-->"

TWO = {"Claudebot": ["coordinator", "reviewer", "qa-tester"],
       "DeepSeek": ["developer"]}
THREE = {"Claudebot": ["coordinator", "reviewer", "qa-tester"],
         "DeepSeek": ["developer", "reviewer"],
         "Codex": ["developer", "reviewer"]}


def verdict(body_head=HEAD, who="Claudebot"):
    return {"body": (f"Reviewed at {body_head[:7]}.\n**Verdict: merge.**\n"
                     f"QA: pass at {body_head[:7]}.\n— {who}")}


def declaration(head=HEAD, alias="Claudebot", *, repo=REPO, pr=PR, raw=None):
    if raw is not None:
        body = f"{MARKER} {raw} {END}\nQA stand-in declaration."
    else:
        payload = {"alias": alias, "covers": [], "head": head, "pr": pr,
                   "reason": "stand-in", "repo": repo}
        body = (f"{MARKER} {json.dumps(payload, sort_keys=True)} {END}\n"
                "QA stand-in declaration for this PR and head.")
    return {"body": body}


def view(comments, *, authors=("Antigravity",), number=PR, repo=REPO, head=HEAD):
    return {
        "headRefOid": head, "number": number,
        "url": f"https://github.com/{repo}/pull/{number}",
        "files": [],
        "comments": list(comments),
        "statusCheckRollup": [{"name": "lint", "status": "COMPLETED",
                               "conclusion": "SUCCESS"}],
        "commits": [{"authors": [{"name": name} for name in authors]}],
    }


class StandinDeclarationTests(unittest.TestCase):
    def test_a_shared_signer_needs_a_declaration_even_with_two_eligible_bots(self):
        missing = mg.evaluate(view([verdict()]), eligible=TWO)
        self.assertTrue(any("different bots" in item for item in missing), missing)

    def test_no_snapshot_and_no_declaration_fails_closed(self):
        missing = mg.evaluate(view([verdict()]))
        self.assertTrue(any("different bots" in item for item in missing), missing)

    def test_a_declared_standin_lets_one_signer_pass_even_with_three_eligible_bots(self):
        single = {}
        missing = mg.evaluate(view([verdict(), declaration()]), eligible=THREE,
                              single=single)
        self.assertEqual(missing, [])
        self.assertTrue(single.get("single_verifier"))
        self.assertEqual(single.get("who"), "Claudebot")

    def test_a_declaration_for_another_head_does_not_count(self):
        missing = mg.evaluate(view([verdict(), declaration(head=OTHER)]), eligible=TWO)
        self.assertTrue(any("different bots" in item for item in missing), missing)

    def test_a_declaration_for_another_alias_does_not_count(self):
        missing = mg.evaluate(view([verdict(), declaration(alias="Reasonix")]),
                              eligible=TWO)
        self.assertTrue(any("different bots" in item for item in missing), missing)

    def test_a_declaration_for_another_pr_does_not_count(self):
        for wrong in ({"pr": 999}, {"repo": "someone/else"}):
            with self.subTest(wrong=wrong):
                row = declaration(**wrong)
                missing = mg.evaluate(view([verdict(), row]), eligible=TWO)
                self.assertTrue(any("different bots" in item for item in missing), missing)

    def test_a_malformed_declaration_fails_closed(self):
        for raw in ("{not json", "[]", '"text"', "{}", '{"head": "' + HEAD + '"}'):
            with self.subTest(raw=raw):
                row = declaration(raw=raw)
                missing = mg.evaluate(view([verdict(), row]), eligible=TWO)
                self.assertTrue(any("different bots" in item for item in missing), missing)

    def test_a_declaration_posted_before_any_verdict_does_not_count(self):
        missing = mg.evaluate(view([declaration(), verdict()]), eligible=TWO)
        self.assertTrue(any("different bots" in item for item in missing), missing)

    def test_a_declaration_naming_an_author_is_ignored(self):
        pr_view = view([verdict(), declaration(alias="DeepSeek")])
        self.assertEqual(mg.qa_standins_from_view(
            pr_view, HEAD, authors=("DeepSeek",)), set())

    def test_a_view_without_a_pr_identity_fails_closed(self):
        pr_view = view([verdict(), declaration()], authors=("Antigravity",))
        pr_view.pop("url")
        pr_view.pop("number")
        missing = mg.evaluate(pr_view, eligible=THREE)
        self.assertTrue(any("different bots" in item for item in missing), missing)

    def test_a_declaration_without_a_readable_eligibility_snapshot_fails_closed(self):
        missing = mg.evaluate(view([verdict(), declaration()]))
        self.assertTrue(any("eligibility snapshot" in item for item in missing), missing)

    def test_three_eligible_bots_without_a_declaration_still_refuse(self):
        missing = mg.evaluate(view([verdict()]), eligible=THREE)
        self.assertTrue(any("different bots" in item for item in missing), missing)

    def test_a_qa_pass_from_a_different_signer_needs_no_declaration(self):
        other = {"body": f"QA: pass at {HEAD[:7]}.\n— Antigravity"}
        missing = mg.evaluate(view([verdict(), other], authors=("DeepSeek",)),
                              eligible=THREE)
        self.assertEqual(missing, [])

    def test_the_author_is_never_a_declared_standin(self):
        missing = mg.evaluate(
            view([verdict(who="DeepSeek"), declaration(alias="DeepSeek")],
                 authors=("DeepSeek",)), eligible=THREE)
        self.assertIn("a reviewer's merge verdict", missing)
        self.assertIn("a QA pass", missing)


class GuardStandinDeclarationTests(unittest.TestCase):
    def run_guard(self, env, pr_view, body):
        calls = []

        def fake_run(argv):
            calls.append(list(argv))
            if "view" in argv:
                return 0, json.dumps(pr_view)
            return 0, ""

        with TemporaryDirectory() as tmp:
            real_gh = Path(tmp) / "gh"
            real_gh.write_text("", encoding="utf-8")
            full = {"SWARMLY_REAL_GH": str(real_gh), **env}
            with mock.patch.dict(os.environ, full), \
                    mock.patch.object(guard, "_gh_run", side_effect=fake_run), \
                    mock.patch.object(guard.subprocess, "call", return_value=0):
                code = guard.main(["gh", "pr", "comment", str(PR), "--body", body])
        self.assertEqual(code, 0)
        return [argv[argv.index("--body") + 1] for argv in calls
                if "comment" in argv and "--body" in argv]

    def eligible(self, tmp, bots, stand_ins=()):
        path = Path(tmp) / "merge-eligible.json"
        path.write_text(json.dumps({"bots": bots, "stand_ins": list(stand_ins)}),
                        encoding="utf-8")
        return str(path)

    @staticmethod
    def declarations(posts):
        out = []
        for body in posts:
            if MARKER not in body:
                continue
            start = body.index(MARKER) + len(MARKER)
            end = body.index(END, start)
            out.append(json.loads(body[start:end].strip()))
        return out

    def test_the_guard_declares_a_published_qa_standin_on_a_qa_pass(self):
        with TemporaryDirectory() as tmp:
            env = {"SWARMLY_ALIAS": "Reasonix",
                   "SWARMLY_MERGE_ELIGIBLE_FILE": self.eligible(
                       tmp,
                       {"Codex": ["qa-tester"], "Reasonix": ["reviewer"],
                        "DeepSeek": ["developer"]},
                       [{"frozen": "Codex", "role": "qa-tester",
                         "stand_in": "Reasonix"}])}
            body = (f"Reviewed at {HEAD[:7]}.\n**Verdict: merge.**\n"
                    f"QA: pass at {HEAD[:7]}.\n— Reasonix")
            pr_view = view([], authors=("DeepSeek",))
            rows = self.declarations(self.run_guard(env, pr_view, body))
        self.assertEqual(len(rows), 1, rows)
        self.assertEqual(rows[0]["alias"], "Reasonix")
        self.assertEqual(rows[0]["head"], HEAD)
        self.assertEqual(rows[0]["repo"], REPO)
        self.assertEqual(rows[0]["pr"], PR)

    def test_the_guard_declares_the_sole_eligible_verifier_below_three(self):
        with TemporaryDirectory() as tmp:
            env = {"SWARMLY_ALIAS": "Claudebot",
                   "SWARMLY_MERGE_ELIGIBLE_FILE": self.eligible(tmp, TWO)}
            body = verdict(who="Claudebot")["body"]
            rows = self.declarations(self.run_guard(env, view([]), body))
        self.assertEqual(len(rows), 1, rows)
        self.assertEqual(rows[0]["alias"], "Claudebot")
        self.assertEqual(rows[0]["head"], HEAD)

    def test_the_guard_will_not_declare_the_pr_author(self):
        with TemporaryDirectory() as tmp:
            env = {"SWARMLY_ALIAS": "Claudebot",
                   "SWARMLY_MERGE_ELIGIBLE_FILE": self.eligible(tmp, TWO)}
            body = verdict(who="Claudebot")["body"]
            pr_view = view([], authors=("Claudebot",))
            rows = self.declarations(self.run_guard(env, pr_view, body))
        self.assertEqual(rows, [])

    def test_the_guard_does_not_declare_with_three_eligible_and_no_standin(self):
        with TemporaryDirectory() as tmp:
            env = {"SWARMLY_ALIAS": "Claudebot",
                   "SWARMLY_MERGE_ELIGIBLE_FILE": self.eligible(tmp, THREE)}
            body = verdict(who="Claudebot")["body"]
            rows = self.declarations(self.run_guard(env, view([]), body))
        self.assertEqual(rows, [])

    def test_the_guard_will_not_declare_a_standin_who_authored_the_pr(self):
        with TemporaryDirectory() as tmp:
            env = {"SWARMLY_ALIAS": "Reasonix",
                   "SWARMLY_MERGE_ELIGIBLE_FILE": self.eligible(
                       tmp,
                       {"Codex": ["qa-tester"], "Reasonix": ["reviewer"],
                        "DeepSeek": ["developer"]},
                       [{"frozen": "Codex", "role": "qa-tester",
                         "stand_in": "Reasonix"}])}
            body = verdict(who="Reasonix")["body"]
            pr_view = view([], authors=("Reasonix",))
            rows = self.declarations(self.run_guard(env, pr_view, body))
        self.assertEqual(rows, [])

    def test_the_guard_does_not_declare_a_non_verifier_below_three(self):
        with TemporaryDirectory() as tmp:
            env = {"SWARMLY_ALIAS": "DeepSeek",
                   "SWARMLY_MERGE_ELIGIBLE_FILE": self.eligible(tmp, TWO)}
            body = verdict(who="DeepSeek")["body"]
            rows = self.declarations(self.run_guard(env, view([]), body))
        self.assertEqual(rows, [])

    def test_the_guard_does_not_declare_when_the_pr_identity_is_unreadable(self):
        with TemporaryDirectory() as tmp:
            env = {"SWARMLY_ALIAS": "Claudebot",
                   "SWARMLY_MERGE_ELIGIBLE_FILE": self.eligible(tmp, TWO)}
            body = verdict(who="Claudebot")["body"]
            pr_view = view([])
            pr_view.pop("url")
            pr_view.pop("number")
            pr_view.pop("commits")
            rows = self.declarations(self.run_guard(env, pr_view, body))
        self.assertEqual(rows, [])

    def test_the_guard_does_not_declare_from_a_malformed_standin_snapshot(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "merge-eligible.json"
            path.write_text(json.dumps({"bots": THREE, "stand_ins": [{"role": "qa-tester"}]}),
                            encoding="utf-8")
            env = {"SWARMLY_ALIAS": "Reasonix",
                   "SWARMLY_MERGE_ELIGIBLE_FILE": str(path)}
            body = verdict(who="Reasonix")["body"]
            rows = self.declarations(self.run_guard(env, view([]), body))
        self.assertEqual(rows, [])

    def test_the_guard_does_not_declare_without_a_readable_snapshot(self):
        env = {"SWARMLY_ALIAS": "Claudebot",
               "SWARMLY_MERGE_ELIGIBLE_FILE": str(Path("/nonexistent/eligible.json"))}
        body = verdict(who="Claudebot")["body"]
        rows = self.declarations(self.run_guard(env, view([]), body))
        self.assertEqual(rows, [])

    def test_the_guard_does_not_declare_on_a_bare_merge_verdict(self):
        with TemporaryDirectory() as tmp:
            env = {"SWARMLY_ALIAS": "Reasonix",
                   "SWARMLY_MERGE_ELIGIBLE_FILE": self.eligible(
                       tmp, TWO,
                       [{"frozen": "Codex", "role": "qa-tester",
                         "stand_in": "Reasonix"}])}
            body = f"Reviewed at {HEAD[:7]}.\n**Verdict: merge.**\n— Reasonix"
            rows = self.declarations(self.run_guard(env, view([]), body))
        self.assertEqual(rows, [])

    def test_the_guard_does_not_declare_a_standin_for_another_role(self):
        with TemporaryDirectory() as tmp:
            env = {"SWARMLY_ALIAS": "Reasonix",
                   "SWARMLY_MERGE_ELIGIBLE_FILE": self.eligible(
                       tmp,
                       {"Reasonix": ["reviewer"], "DeepSeek": ["reviewer"],
                        "Claudebot": ["reviewer"], "Codex": ["developer"]},
                       [{"frozen": "Codex", "role": "reviewer",
                         "stand_in": "Reasonix"}])}
            body = verdict(who="Reasonix")["body"]
            rows = self.declarations(self.run_guard(env, view([]), body))
        self.assertEqual(rows, [])

    def test_the_guard_does_not_duplicate_an_existing_declaration(self):
        with TemporaryDirectory() as tmp:
            env = {"SWARMLY_ALIAS": "Claudebot",
                   "SWARMLY_MERGE_ELIGIBLE_FILE": self.eligible(tmp, TWO)}
            body = verdict(who="Claudebot")["body"]
            pr_view = view([{"body": body}, declaration()])
            rows = self.declarations(self.run_guard(env, pr_view, body))
        self.assertEqual(rows, [])


class TransportSnapshotTests(unittest.TestCase):
    def test_the_published_snapshot_carries_the_stand_ins(self):
        from swarmly.telegram import channel as channel_mod
        from tests.test_telegram_channel import make_channel
        with TemporaryDirectory() as tmp:
            channel = make_channel()
            channel.control_roles = lambda: {
                "Reasonix": "reviewer", "Codex": "qa-tester",
                "DeepSeek": "developer"}
            channel.stand_ins = lambda: {"Codex": ("qa-tester", "Reasonix")}
            path = Path(tmp) / "merge-eligible.json"
            with mock.patch.object(channel_mod, "_state_file", return_value=path):
                out = channel._publish_merge_eligibility()
            self.assertEqual(out, path)
            data = json.loads(path.read_text(encoding="utf-8"))
            self.assertIn({"frozen": "Codex", "role": "qa-tester",
                           "stand_in": "Reasonix"}, data.get("stand_ins", []))


if __name__ == "__main__":      # pragma: no cover
    unittest.main()
