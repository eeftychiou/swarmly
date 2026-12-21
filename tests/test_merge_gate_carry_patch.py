"""W6 (#624): the recorded fingerprint survives a clean rebase and refuses an edited patch.

These are the caller-level acceptance cases: real commits, real rebase, the production
``check()`` path with the real ``reviewed_patches()`` record. ``view`` is passed in so the
test exercises git and the record, not ``gh``.
"""

from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from swarmly.telegram import merge_gate as mg
from tests.gitenv import git_env

SIGN = "\n— Antigravity"


def run_git(repo: Path, *args: str, env: dict) -> str:
    done = subprocess.run(["git", *args], cwd=str(repo), capture_output=True, text=True,
                          env=git_env(env))
    if done.returncode != 0:
        raise AssertionError(f"git {' '.join(args)}: {done.stderr}")
    return done.stdout.strip()


class PatchSignatureTests(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.patches = str(self.root / "merge-patches.json")
        self.env = git_env({"SWARMLY_MERGE_PATCH_FILE": self.patches})
        run_git(self.repo, "init", "-q", "-b", "main", env=self.env)
        run_git(self.repo, "config", "user.name", "Test", env=self.env)
        run_git(self.repo, "config", "user.email", "test@a2a.local", env=self.env)
        (self.repo / "a.txt").write_text("base\n", encoding="utf-8")
        run_git(self.repo, "add", "-A", env=self.env)
        run_git(self.repo, "commit", "-qm", "base", env=self.env)
        self.base = run_git(self.repo, "rev-parse", "HEAD", env=self.env)
        run_git(self.repo, "checkout", "-qb", "feat", env=self.env)
        (self.repo / "b.txt").write_text("one\n", encoding="utf-8")
        run_git(self.repo, "add", "-A", env=self.env)
        run_git(self.repo, "commit", "-qm", "the change", env=self.env)
        self.old_head = run_git(self.repo, "rev-parse", "HEAD", env=self.env)

    def rebase(self):
        """Move `feat` onto a new `main` commit; the patch is unchanged."""
        run_git(self.repo, "checkout", "-q", "main", env=self.env)
        (self.repo / "c.txt").write_text("unrelated\n", encoding="utf-8")
        run_git(self.repo, "add", "-A", env=self.env)
        run_git(self.repo, "commit", "-qm", "new base", env=self.env)
        new_base = run_git(self.repo, "rev-parse", "HEAD", env=self.env)
        run_git(self.repo, "checkout", "-q", "feat", env=self.env)
        run_git(self.repo, "rebase", "-q", "main", env=self.env)
        return new_base, run_git(self.repo, "rev-parse", "HEAD", env=self.env)

    def view(self, head, base, *comments):
        flat = []
        for item in comments:
            flat.extend(item if isinstance(item, (list, tuple)) else [item])
        return {"headRefOid": head, "baseRefOid": base,
                "statusCheckRollup": [{"name": "lint", "status": "COMPLETED",
                                       "conclusion": "SUCCESS"}],
                "comments": [{"body": body} for body in flat],
                "commits": [{"authors": [{"name": "Claudebot"}]}],
                "files": [{"path": "b.txt"}],
                "url": "https://github.com/owner/repo/pull/1", "number": 1}

    def body(self, head=None):
        at = (head or self.old_head)[:7]
        return [f"Reviewed at {at}.\nVerdict: merge.\n— Antigravity",
                f"QA: pass at {at}.\n— Codex"]

    def test_a_clean_rebase_keeps_the_signature(self):
        old = mg.patch_signature(self.base, self.old_head, cwd=str(self.repo), env=self.env)
        new_base, new_head = self.rebase()
        new = mg.patch_signature(new_base, new_head, cwd=str(self.repo), env=self.env)
        self.assertTrue(old)
        self.assertEqual(old, new)

    def test_an_edited_patch_changes_the_signature(self):
        old = mg.patch_signature(self.base, self.old_head, cwd=str(self.repo), env=self.env)
        (self.repo / "b.txt").write_text("two\n", encoding="utf-8")
        run_git(self.repo, "commit", "-qam", "edited", env=self.env)
        new_head = run_git(self.repo, "rev-parse", "HEAD", env=self.env)
        new = mg.patch_signature(self.base, new_head, cwd=str(self.repo), env=self.env)
        self.assertNotEqual(old, new)

    def test_a_whitespace_only_edit_is_not_the_same_change(self):
        """patch-id alone can gloss whitespace; the full tree diff must still refuse it."""
        old = mg.patch_signature(self.base, self.old_head, cwd=str(self.repo), env=self.env)
        (self.repo / "b.txt").write_text("one \n", encoding="utf-8")
        run_git(self.repo, "commit", "-qam", "trailing space", env=self.env)
        new_head = run_git(self.repo, "rev-parse", "HEAD", env=self.env)
        new = mg.patch_signature(self.base, new_head, cwd=str(self.repo), env=self.env)
        self.assertNotEqual(old, new)

    def test_the_same_tree_resplit_into_other_commits_does_not_carry(self):
        """Same content, different commit series: not a clean rebase, so no carry."""
        (self.repo / "c.txt").write_text("second\n", encoding="utf-8")
        run_git(self.repo, "add", "-A", env=self.env)
        run_git(self.repo, "commit", "-qm", "second commit", env=self.env)
        two = run_git(self.repo, "rev-parse", "HEAD", env=self.env)
        tree = run_git(self.repo, "rev-parse", "HEAD^{tree}", env=self.env)
        old = mg.patch_signature(self.base, two, cwd=str(self.repo), env=self.env)
        run_git(self.repo, "reset", "-q", "--soft", self.base, env=self.env)
        run_git(self.repo, "commit", "-qm", "one squashed commit", env=self.env)
        squashed = run_git(self.repo, "rev-parse", "HEAD", env=self.env)
        self.assertEqual(tree, run_git(self.repo, "rev-parse", "HEAD^{tree}", env=self.env))
        new = mg.patch_signature(self.base, squashed, cwd=str(self.repo), env=self.env)
        self.assertNotEqual(old, new)

    def test_check_carries_the_verdict_after_a_clean_rebase(self):
        old_view = self.view(self.old_head, self.base, self.body())
        self.assertIsNone(mg.check("gh", ["pr", "merge", "1"], self.env,
                                   view=old_view, cwd=str(self.repo)))
        new_base, new_head = self.rebase()
        carried = self.view(new_head, new_base, self.body())
        self.assertIsNone(mg.check("gh", ["pr", "merge", "1"], self.env,
                                   view=carried, cwd=str(self.repo)))

    def test_an_unprovable_clean_rebase_does_not_carry(self):
        """None is not proof: if range-diff cannot run, the verdict gets a fresh review."""
        old_view = self.view(self.old_head, self.base, self.body())
        self.assertIsNone(mg.check("gh", ["pr", "merge", "1"], self.env,
                                   view=old_view, cwd=str(self.repo)))
        new_base, new_head = self.rebase()
        carried = self.view(new_head, new_base, self.body())
        with mock.patch.object(mg, "_clean_rebase", return_value=None):
            why = mg.check("gh", ["pr", "merge", "1"], self.env,
                           view=carried, cwd=str(self.repo))
        self.assertIn("a reviewer's merge verdict", why or "")

    def test_check_refuses_the_verdict_when_the_patch_was_edited(self):
        old_view = self.view(self.old_head, self.base, self.body())
        self.assertIsNone(mg.check("gh", ["pr", "merge", "1"], self.env,
                                   view=old_view, cwd=str(self.repo)))
        new_base, _ = self.rebase()
        (self.repo / "b.txt").write_text("two\n", encoding="utf-8")
        run_git(self.repo, "commit", "-qam", "edited after the review", env=self.env)
        edited = run_git(self.repo, "rev-parse", "HEAD", env=self.env)
        why = mg.check("gh", ["pr", "merge", "1"], self.env,
                       view=self.view(edited, new_base, self.body()), cwd=str(self.repo))
        self.assertIn("a reviewer's merge verdict", why or "")

    def test_a_missing_record_fails_closed(self):
        """No record of the reviewed head: a fresh review, even on an identical patch."""
        _, new_head = self.rebase()
        if os.path.exists(self.patches):
            os.unlink(self.patches)
        new_base = run_git(self.repo, "rev-parse", "main", env=self.env)
        why = mg.check("gh", ["pr", "merge", "1"], self.env,
                       view=self.view(new_head, new_base, self.body()), cwd=str(self.repo))
        self.assertIn("a reviewer's merge verdict", why or "")


if __name__ == "__main__":
    unittest.main()
