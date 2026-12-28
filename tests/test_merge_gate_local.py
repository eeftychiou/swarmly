"""The merge gate on the permitted local merge path (#540, F2).

AGENTS.md §4 says a PR merges as a local ``git merge --no-ff`` plus push, but the gate only
ran before ``gh pr merge``. The pre-push hook now walks the pushed first-parent chain: every
commit going to main must be a two-parent merge whose second parent passes the gate for its
PR, and an unresolvable or unreadable PR fails closed. The empty-remote first push is exempt.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from swarmly.telegram import guard
from tests.gitenv import TEST_IDENTITY, git_env, shim

GIT_ENV = dict(TEST_IDENTITY, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull)

_FAKE_GH_PY = """import os
import sys


def env(name, default=""):
    return os.environ.get(name, default)


args = sys.argv[1:]
with open(env("FAKE_GH_LOG", os.devnull), "a", encoding="utf-8") as log:
    log.write(" ".join(args) + "\\n")
if args[:2] == ["pr", "list"]:
    with open(env("FAKE_GH_LIST"), encoding="utf-8") as handle:
        sys.stdout.write(handle.read())
    sys.exit(int(env("FAKE_GH_LIST_CODE", "0") or "0"))
if args[:2] == ["pr", "view"]:
    folder = env("FAKE_GH_VIEW_DIR")
    path = (os.path.join(folder, "view-%s.json" % (args[2] if len(args) > 2 else ""))
            if folder else env("FAKE_GH_VIEW"))
    with open(path, encoding="utf-8") as handle:
        sys.stdout.write(handle.read())
    sys.exit(int(env("FAKE_GH_VIEW_CODE", "0") or "0"))
if args[:1] == ["api"]:
    sys.stdout.write('{"filename": "feature.txt"}\\n')
    sys.exit(0)
sys.stderr.write("unexpected gh: %s\\n" % " ".join(args))
sys.exit(2)
"""


def git_try(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True,
                          env=git_env(**GIT_ENV))


def git(cwd, *args):
    done = git_try(cwd, *args)
    if done.returncode != 0:
        raise AssertionError(f"git {args} failed: {done.stderr}")
    return done.stdout.strip()


class LocalMergeGateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.work = self.root / "work"
        self.work.mkdir()
        git(self.work, "init", "-q", "-b", "main")
        (self.work / "feature.txt").write_text("base\n", encoding="utf-8")
        git(self.work, "add", "feature.txt")
        git(self.work, "commit", "-qm", "base")
        self.base = git(self.work, "rev-parse", "HEAD")
        git(self.work, "checkout", "-q", "-b", "feat/x")
        (self.work / "feature.txt").write_text("changed\n", encoding="utf-8")
        git(self.work, "commit", "-qam", "change")
        self.head = git(self.work, "rev-parse", "HEAD")
        git(self.work, "checkout", "-q", "main")
        git(self.work, "merge", "-q", "--no-ff", "feat/x", "-m", "Merge feat/x")
        self.merge_tip = git(self.work, "rev-parse", "HEAD")
        self.assertNotEqual(self.head, self.merge_tip)

        self.fake_gh = shim(self.root, "fake-gh", _FAKE_GH_PY)
        self.list_file = self.root / "list.json"
        self.view_file = self.root / "view.json"
        self.log = self.root / "gh.log"

    def view(self, comments=(), *, files=("feature.txt",), head=None, number=42):
        head = self.head if head is None else head
        flat = []
        for item in comments:
            flat.extend(item if isinstance(item, (list, tuple)) else [item])
        return {
            "headRefOid": head, "number": number,
            "url": f"https://github.com/eeftychiou/swarmly/pull/{number}",
            "files": [{"path": path} for path in files],
            "comments": [{"authorAssociation": "COLLABORATOR", "body": body} for body in flat],
            "statusCheckRollup": [{"name": "lint", "status": "COMPLETED",
                                   "conclusion": "SUCCESS"}],
            "commits": [{"authors": [{"name": "DeepSeek"}]}],
            "isDraft": False,
        }

    def passing_comments(self, head=None):
        head = self.head if head is None else head
        return [f"Reviewed at {head[:7]}.\nVerdict: merge.\n— Claudebot",
                f"QA: pass at {head[:7]}.\n— Antigravity"]

    def pre_push(self, prs, view=None, *, views=None, local_tip=None, remote=None,
                 real_gh=None, list_code=0, role="coordinator", branch="main",
                 drift="", extra_env=None):
        self.list_file.write_text(json.dumps(prs), encoding="utf-8")
        view_dir = ""
        if views is not None:
            folder = self.root / "views"
            folder.mkdir(exist_ok=True)
            for number, data in views.items():
                (folder / f"view-{number}.json").write_text(
                    data if isinstance(data, str) else json.dumps(data), encoding="utf-8")
            view_dir = str(folder)
        else:
            self.view_file.write_text(
                view if isinstance(view, str) else json.dumps(view), encoding="utf-8")
        env = guard.prepare(
            self.root / "guard", role, git_env(**GIT_ENV),
            alias="Claudebot", approvals=str(self.root / "approvals.json"),
            drift=drift, protected_paths=[], security_paths=[],
        )
        env.update({
            "SWARMLY_REAL_GH": str(self.fake_gh if real_gh is None else real_gh),
            "FAKE_GH_LIST": str(self.list_file),
            "FAKE_GH_VIEW": str(self.view_file),
            "FAKE_GH_VIEW_DIR": view_dir,
            "FAKE_GH_LOG": str(self.log),
            "FAKE_GH_LIST_CODE": str(list_code),
        })
        if extra_env:
            env.update(extra_env)
        remote_sha = self.base if remote is None else remote
        tip = self.merge_tip if local_tip is None else local_tip
        line = (f"refs/heads/{branch} {tip} "
                f"refs/heads/{branch} {remote_sha}\n")
        return subprocess.run(
            [sys.executable, "-I", "-S", str(Path(guard.__file__).resolve()),
             "pre-push", "origin", "https://github.com/eeftychiou/swarmly.git"],
            cwd=str(self.work), input=line, text=True, capture_output=True, env=env,
        )

    def test_a_local_merge_with_a_passing_gate_is_allowed(self):
        done = self.pre_push([{"number": 42, "headRefOid": self.head}],
                             self.view([self.passing_comments()]))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertTrue(self.log.exists(), "the merge gate did not ask gh about the PR")
        logged = self.log.read_text(encoding="utf-8")
        self.assertIn(f"pr list --search {self.head}", logged)
        self.assertNotIn(self.merge_tip, logged)

    def test_a_local_merge_without_the_gate_verdicts_is_refused(self):
        done = self.pre_push([{"number": 42, "headRefOid": self.head}], self.view())
        self.assertEqual(done.returncode, guard.REFUSED, done.stderr)
        self.assertIn("merge gate is not met", done.stderr)
        self.assertIn("a reviewer's merge verdict", done.stderr)
        self.assertIn("a QA pass", done.stderr)
        self.assertIn(f"pr list --search {self.head}",
                      self.log.read_text(encoding="utf-8"))

    def test_an_unresolvable_pr_of_the_merged_head_fails_closed(self):
        done = self.pre_push([], self.view([self.passing_comments()]))
        self.assertEqual(done.returncode, guard.REFUSED, done.stderr)
        self.assertIn("cannot resolve the pull request", done.stderr)

    def test_an_unreadable_pr_view_fails_closed(self):
        done = self.pre_push([{"number": 42, "headRefOid": self.head}], "{not json")
        self.assertEqual(done.returncode, guard.REFUSED, done.stderr)
        self.assertIn("cannot read pull request", done.stderr)

    def test_a_failing_gh_lookup_fails_closed(self):
        done = self.pre_push([{"number": 42, "headRefOid": self.head}],
                             self.view([self.passing_comments()]), list_code=1)
        self.assertEqual(done.returncode, guard.REFUSED, done.stderr)
        self.assertIn("cannot resolve the pull request", done.stderr)

    def test_a_row_for_another_head_is_not_resolved(self):
        done = self.pre_push([{"number": 42, "headRefOid": self.merge_tip}],
                             self.view([self.passing_comments()]))
        self.assertEqual(done.returncode, guard.REFUSED, done.stderr)
        self.assertIn("cannot resolve the pull request", done.stderr)

    def test_two_open_prs_at_the_same_head_are_ambiguous_and_refused(self):
        rows = [{"number": 41, "headRefOid": self.head},
                {"number": 42, "headRefOid": self.head}]
        done = self.pre_push(rows, self.view([self.passing_comments()]))
        self.assertEqual(done.returncode, guard.REFUSED, done.stderr)
        self.assertIn("cannot resolve the pull request", done.stderr)

    def test_a_missing_gh_fails_closed(self):
        done = self.pre_push([{"number": 42, "headRefOid": self.head}],
                             self.view([self.passing_comments()]), real_gh="")
        self.assertEqual(done.returncode, guard.REFUSED, done.stderr)
        self.assertIn("gh is not available", done.stderr)

    def test_a_merge_tip_on_a_feature_branch_is_not_gated(self):
        done = self.pre_push([], self.view(), role="developer", branch="feat/other",
                             real_gh=str(self.root / "no-gh"))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertFalse(self.log.exists())

    def test_gate_off_on_a_local_merge_is_allowed_and_recorded_as_bypass(self):
        ledger = self.root / "drift.json"
        done = self.pre_push([], self.view(), real_gh=str(self.root / "no-gh"),
                             drift=str(ledger),
                             extra_env={"SWARMLY_MERGE_GATE": "off"})
        self.assertEqual(done.returncode, 0, done.stderr)
        inbox = ledger.with_suffix(".inbox.jsonl")
        self.assertTrue(inbox.is_file(), "the gate-off bypass was not recorded")
        self.assertIn("merge_gate_bypassed", inbox.read_text(encoding="utf-8"))
        self.assertFalse(self.log.exists())

    def test_stacked_merges_gate_every_merge_in_the_push(self):
        git(self.work, "checkout", "-q", "-b", "feat/y")
        (self.work / "feature2.txt").write_text("y\n", encoding="utf-8")
        git(self.work, "add", "feature2.txt")
        git(self.work, "commit", "-qm", "y")
        head_y = git(self.work, "rev-parse", "HEAD")
        git(self.work, "checkout", "-q", "main")
        git(self.work, "merge", "-q", "--no-ff", "feat/y", "-m", "Merge feat/y")
        tip = git(self.work, "rev-parse", "HEAD")
        rows = [{"number": 41, "headRefOid": self.head},
                {"number": 42, "headRefOid": head_y}]
        views = {
            41: self.view([], head=self.head, number=41, files=("feature.txt",)),
            42: self.view([self.passing_comments(head_y)], head=head_y, number=42,
                          files=("feature2.txt",)),
        }
        done = self.pre_push(rows, views=views, local_tip=tip)
        self.assertEqual(done.returncode, guard.REFUSED, done.stderr)
        self.assertIn("a reviewer's merge verdict", done.stderr)

    def _direct_commit_under_merge(self):
        git(self.work, "checkout", "-q", "-B", "main", self.base)
        (self.work / "direct.txt").write_text("direct\n", encoding="utf-8")
        git(self.work, "add", "direct.txt")
        git(self.work, "commit", "-qm", "direct")
        git(self.work, "checkout", "-q", "-b", "feat/y", self.base)
        (self.work / "feature.txt").write_text("y\n", encoding="utf-8")
        git(self.work, "commit", "-qam", "y")
        head_y = git(self.work, "rev-parse", "HEAD")
        git(self.work, "checkout", "-q", "main")
        git(self.work, "merge", "-q", "--no-ff", "feat/y", "-m", "Merge feat/y")
        return head_y, git(self.work, "rev-parse", "HEAD")

    def test_a_direct_commit_under_a_merge_is_refused(self):
        head_y, tip = self._direct_commit_under_merge()
        done = self.pre_push(
            [{"number": 42, "headRefOid": head_y}],
            self.view([self.passing_comments(head_y)], head=head_y),
            local_tip=tip,
        )
        self.assertEqual(done.returncode, guard.REFUSED, done.stderr)
        self.assertIn("not a merge", done.stderr)

    def test_gate_off_still_refuses_a_direct_commit_under_a_merge(self):
        head_y, tip = self._direct_commit_under_merge()
        done = self.pre_push(
            [{"number": 42, "headRefOid": head_y}],
            self.view([self.passing_comments(head_y)], head=head_y),
            local_tip=tip, real_gh=str(self.root / "no-gh"),
            extra_env={"SWARMLY_MERGE_GATE": "off"},
        )
        self.assertEqual(done.returncode, guard.REFUSED, done.stderr)
        self.assertIn("not a merge", done.stderr)

    def test_a_failed_rev_list_refuses_the_push(self):
        real_git = shutil.which("git", path=git_env().get("PATH")) or "git"
        wrapper = shim(self.root, "git-no-first-parent", f"""import subprocess
import sys

args = sys.argv[1:]
if "--first-parent" in args:
    sys.exit(128)
sys.exit(subprocess.call([{real_git!r}, *args]))
""")
        done = self.pre_push(
            [{"number": 42, "headRefOid": self.head}],
            self.view([self.passing_comments()]),
            extra_env={"SWARMLY_REAL_GIT": str(wrapper)},
        )
        self.assertEqual(done.returncode, guard.REFUSED, done.stderr)
        self.assertIn("cannot read the commits", done.stderr)

    def test_an_octopus_merge_is_refused(self):
        git(self.work, "checkout", "-q", "-B", "main", self.base)
        git(self.work, "checkout", "-q", "-b", "feat/a")
        (self.work / "a.txt").write_text("a\n", encoding="utf-8")
        git(self.work, "add", "a.txt")
        git(self.work, "commit", "-qm", "a")
        git(self.work, "checkout", "-q", "-b", "feat/b", self.base)
        (self.work / "b.txt").write_text("b\n", encoding="utf-8")
        git(self.work, "add", "b.txt")
        git(self.work, "commit", "-qm", "b")
        git(self.work, "checkout", "-q", "main")
        git(self.work, "merge", "-q", "--no-ff", "feat/a", "feat/b", "-m", "Octopus")
        tip = git(self.work, "rev-parse", "HEAD")
        self.assertEqual(len(git(self.work, "rev-list", "--parents", "-n", "1", tip).split()),
                         4)
        done = self.pre_push([], self.view(), local_tip=tip,
                             real_gh=str(self.root / "no-gh"))
        self.assertEqual(done.returncode, guard.REFUSED, done.stderr)
        self.assertIn("more than two parents", done.stderr)

    def test_an_evil_merge_with_extra_edits_is_refused(self):
        git(self.work, "checkout", "-q", "-B", "main", self.base)
        git(self.work, "checkout", "-q", "-b", "feat/evil", self.base)
        (self.work / "feature.txt").write_text("pr change\n", encoding="utf-8")
        git(self.work, "commit", "-qam", "pr change")
        head_e = git(self.work, "rev-parse", "HEAD")
        git(self.work, "checkout", "-q", "main")
        git(self.work, "merge", "-q", "--no-ff", "feat/evil", "-m", "Merge feat/evil")
        (self.work / "sneaky.txt").write_text("not in the PR\n", encoding="utf-8")
        git(self.work, "add", "sneaky.txt")
        git(self.work, "commit", "--amend", "--no-edit", "-q")
        tip = git(self.work, "rev-parse", "HEAD")
        done = self.pre_push(
            [{"number": 42, "headRefOid": head_e}],
            self.view([self.passing_comments(head_e)], head=head_e),
            local_tip=tip,
        )
        self.assertEqual(done.returncode, guard.REFUSED, done.stderr)
        self.assertIn("differs from a clean merge-tree", done.stderr)

    def test_a_conflict_resolved_merge_is_refused(self):
        git(self.work, "checkout", "-q", "-B", "main", self.base)
        (self.work / "feature.txt").write_text("main line\n", encoding="utf-8")
        git(self.work, "commit", "-qam", "main change")
        main_sha = git(self.work, "rev-parse", "HEAD")
        git(self.work, "checkout", "-q", "-b", "feat/conflict", self.base)
        (self.work / "feature.txt").write_text("pr line\n", encoding="utf-8")
        git(self.work, "commit", "-qam", "pr change")
        head_c = git(self.work, "rev-parse", "HEAD")
        git(self.work, "checkout", "-q", "main")
        conflict = git_try(self.work, "merge", "--no-ff", "--no-commit", "feat/conflict")
        self.assertNotEqual(conflict.returncode, 0)
        (self.work / "feature.txt").write_text("resolved\n", encoding="utf-8")
        git(self.work, "add", "feature.txt")
        git(self.work, "commit", "-qm", "Merge feat/conflict")
        tip = git(self.work, "rev-parse", "HEAD")
        done = self.pre_push(
            [{"number": 42, "headRefOid": head_c}],
            self.view([self.passing_comments(head_c)], head=head_c),
            local_tip=tip, remote=main_sha,
        )
        self.assertEqual(done.returncode, guard.REFUSED, done.stderr)
        self.assertIn("cannot verify a clean merge-tree", done.stderr)

    def test_a_failed_merge_tree_fails_closed(self):
        real_git = shutil.which("git", path=git_env().get("PATH")) or "git"
        wrapper = shim(self.root, "git-no-merge-tree", f"""import subprocess
import sys

args = sys.argv[1:]
if "merge-tree" in args:
    sys.exit(128)
sys.exit(subprocess.call([{real_git!r}, *args]))
""")
        done = self.pre_push(
            [{"number": 42, "headRefOid": self.head}],
            self.view([self.passing_comments()]),
            extra_env={"SWARMLY_REAL_GIT": str(wrapper)},
        )
        self.assertEqual(done.returncode, guard.REFUSED, done.stderr)
        self.assertIn("cannot verify a clean merge-tree", done.stderr)

    def test_creating_main_on_an_empty_remote_stays_exempt(self):
        done = self.pre_push([], self.view([self.passing_comments()]),
                             remote="0" * 40, real_gh=str(self.root / "no-gh"))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertFalse(self.log.exists())


if __name__ == "__main__":      # pragma: no cover
    unittest.main()
