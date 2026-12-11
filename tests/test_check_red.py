"""Unit and caller-level tests for ``scripts/check_red.py`` (W8, #633).

The script has three decisions to get right: a real assertion failure replays, a labelled
new-API failure is evidence, and everything else — an unlabelled exception, a collection error,
a green run, a skip with no platform — is refused. The caller-level tests build a real git repo:
the head test is copied onto the parent, where its assertion fails only if the parent's code is
what actually ran.
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tests.gitenv import git_env

ROOT = Path(__file__).resolve().parent.parent
SPEC = importlib.util.spec_from_file_location("check_red", ROOT / "scripts" / "check_red.py")
assert SPEC and SPEC.loader
check_red = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = check_red
SPEC.loader.exec_module(check_red)

BODY = """Closes #1

## Red

At parent `51e010d`:
`.venv/bin/python -m pytest -q tests/test_project_checkouts.py::TestX::test_y`

```
FAILED tests/test_project_checkouts.py::TestX::test_y
E   AssertionError: '/tmp/a' != ''
```

New API: `Stall` and `check_red` are new here.

Platform-gated test: positive control ..., first real run on windows-latest py3.11.

## Verified

...
"""


def body_with(red: str, *, extra: str = "") -> str:
    return f"Closes #1\n\n## Red\n\n{red}\n{extra}\n\n## Verified\n\n- x\n"


class TestTheClaim(unittest.TestCase):

    def test_a_red_block_names_its_parent_tests_platform_and_new_api(self):
        claim = check_red.parse_claim(BODY)
        self.assertTrue(claim.ok)
        self.assertEqual(claim.parent, "51e010d")
        self.assertEqual(claim.tests, ["tests/test_project_checkouts.py::TestX::test_y"])
        self.assertEqual(claim.files, ["tests/test_project_checkouts.py"])
        self.assertIn("windows-latest", claim.platform)
        self.assertTrue(claim.new_api)

    def test_a_plain_red_block_has_no_new_api_or_platform(self):
        claim = check_red.parse_claim(body_with(
            "At parent 51e010d: `pytest tests/test_owed.py::TestX::test_y`"))
        self.assertTrue(claim.ok)
        self.assertFalse(claim.new_api)
        self.assertEqual(claim.platform, "")

    def test_not_applicable_is_not_a_platform(self):
        claim = check_red.parse_claim(body_with(
            "At parent 51e010d: `pytest tests/test_owed.py::TestX::test_y`",
            extra="Platform-gated test: not applicable — no platform test."))
        self.assertEqual(claim.platform, "")

    def test_a_missing_red_block_is_refused(self):
        claim = check_red.parse_claim("Closes #1\n\n## Verified\n\n- done")
        self.assertFalse(claim.ok)
        self.assertIn("no Red:", claim.problem)

    def test_a_red_without_a_test_id_is_refused(self):
        claim = check_red.parse_claim(body_with("At parent 51e010d: it failed"))
        self.assertFalse(claim.ok)
        self.assertIn("test id", claim.problem)


class TestTheDecision(unittest.TestCase):

    def claim(self, *, new_api: bool = False, platform: str = "") -> object:
        return check_red.Claim(parent="abc1234", tests=["tests/test_x.py::test_x"],
                               files=["tests/test_x.py"], new_api=new_api, platform=platform)

    def test_an_assertion_failure_replays(self):
        out = "FAILED tests/test_x.py::test_x - AssertionError: 1 != 2\n1 failed in 0.1s"
        self.assertTrue(check_red.classify(out, 1, self.claim()).ok)

    def test_a_body_exception_needs_the_new_api_label(self):
        out = "FAILED tests/test_x.py::test_x - TypeError: missing 1 required argument"
        self.assertFalse(check_red.classify(out, 1, self.claim()).ok)
        self.assertTrue(check_red.classify(out, 1, self.claim(new_api=True)).ok)

    def test_a_collection_error_needs_the_new_api_label(self):
        out = "ERROR tests/test_x.py - ImportError: cannot import name 'new_helper'"
        refused = check_red.classify(out, 2, self.claim())
        self.assertFalse(refused.ok)
        self.assertEqual(refused.kind, "collection")
        self.assertTrue(check_red.classify(out, 2, self.claim(new_api=True)).ok)

    def test_a_mix_with_one_assertion_replays(self):
        out = ("ERROR tests/test_y.py - ImportError: x\n"
               "FAILED tests/test_x.py::test_x - AssertionError: 1 != 2")
        self.assertTrue(check_red.classify(out, 1, self.claim()).ok)

    def test_a_green_run_is_not_a_replay(self):
        decision = check_red.classify("2 passed in 0.1s", 0, self.claim())
        self.assertFalse(decision.ok)
        self.assertIn("did not replay", decision.reason)

    def test_a_skip_names_the_platform_and_is_not_proof(self):
        out = "SKIPPED [1] tests/test_x.py:10: windows only"
        decision = check_red.classify(out, 0, self.claim(platform="windows-latest"))
        self.assertFalse(decision.ok)
        self.assertEqual(decision.kind, "skipped")
        self.assertIn("windows-latest", decision.reason)
        self.assertFalse(check_red.classify(out, 0, self.claim()).ok)


class TestTheReplay(unittest.TestCase):
    """A real repo: the head's test fails at the parent only because the parent's code ran."""

    def git(self, repo: Path, *args: str) -> str:
        done = subprocess.run(["git", *args], cwd=str(repo), capture_output=True, text=True,
                              env=git_env())
        if done.returncode != 0:
            raise AssertionError(f"git {' '.join(args)}: {done.stderr}")
        return done.stdout.strip()

    def repo(self, *, parent_value: int, test_body: str) -> dict:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "repo"
        path.mkdir()
        self.git(path, "init", "-q", "-b", "main")
        self.git(path, "config", "user.name", "Test")
        self.git(path, "config", "user.email", "test@a2a.local")
        (path / "app.py").write_text(f"VALUE = {parent_value}\n", encoding="utf-8")
        self.git(path, "add", "-A")
        self.git(path, "commit", "-qm", "parent")
        parent = self.git(path, "rev-parse", "HEAD")
        (path / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
        (path / "tests").mkdir()
        (path / "tests" / "test_x.py").write_text(test_body, encoding="utf-8")
        self.git(path, "add", "-A")
        self.git(path, "commit", "-qm", "the change")
        return {"repo": path, "parent": parent, "head": self.git(path, "rev-parse", "HEAD")}

    def claim(self, parent: str) -> object:
        return check_red.Claim(parent=parent, tests=["tests/test_x.py::test_value"],
                               files=["tests/test_x.py"])

    def test_the_head_test_fails_at_the_parent_and_replays(self):
        made = self.repo(parent_value=1, test_body=(
            "from app import VALUE\n\n\ndef test_value():\n    assert VALUE == 2\n"))
        result = check_red.replay(self.claim(made["parent"]), head=made["head"],
                                  root=made["repo"])
        decision = check_red.classify(result.output, result.code, self.claim(made["parent"]))
        self.assertTrue(decision.ok, result.output)
        self.assertEqual(decision.kind, "assertion")

    def test_a_claimed_red_that_does_not_replay_is_refused(self):
        """The positive control: the same harness cannot turn a green parent into a pass."""
        made = self.repo(parent_value=2, test_body=(
            "from app import VALUE\n\n\ndef test_value():\n    assert VALUE == 2\n"))
        result = check_red.replay(self.claim(made["parent"]), head=made["head"],
                                  root=made["repo"])
        decision = check_red.classify(result.output, result.code, self.claim(made["parent"]))
        self.assertFalse(decision.ok)
        self.assertIn("did not replay", decision.reason)


if __name__ == "__main__":
    unittest.main()
