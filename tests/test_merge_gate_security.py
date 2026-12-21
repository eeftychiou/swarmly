"""A security review for the paths that handle auth, tokens, sandbox and the gate (#648).

A PR touching ``security.review_paths`` needs a ``Security: pass`` from a bot that is not
one of its authors, beside the normal review and QA. A block, or no security word, refuses.
"""

from __future__ import annotations

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from swarmly.telegram import merge_gate as mg
from swarmly.telegram.config import ConfigError
from tests.test_telegram_channel import make_config

HEAD = "95de3e0bc3af50ba13b6f3cf909c003e2519f40c"


def comment(who="Claudebot", *, security=None, head=HEAD, qa_who="Antigravity"):
    """The review verdict (and optional security line) by *who*, plus a separate QA pass."""
    lines = [f"Reviewed at {head[:7]}.", "**Verdict: merge.**"]
    if security:
        lines.append(f"Security: {security} at {head[:7]}.")
    lines.append(f"— {who}")
    return [{"body": "\n".join(lines)},
            {"body": f"QA: pass at {head[:7]}.\n— {qa_who}"}]


def security_only(said, who="Claudebot", head=HEAD):
    """The security-reviewer's own comment: the ``Security:`` line and nothing else."""
    return {"body": f"Security review at {head[:7]}.\n\nSecurity: {said}\n\n— {who}"}


def view(comments, *, files, authors=("DeepSeek",)):
    return {
        "headRefOid": HEAD, "number": 547,
        "url": "https://github.com/eeftychiou/swarmly/pull/547",
        "files": [{"path": path} for path in files],
        "comments": list(comments),
        "statusCheckRollup": [{"name": "lint", "status": "COMPLETED",
                               "conclusion": "SUCCESS"}],
        "commits": [{"authors": [{"name": name} for name in authors]}],
    }


def env(tmp, paths):
    return {"SWARMLY_ALIAS": "Claude",
            "SWARMLY_APPROVALS_FILE": str(Path(tmp) / "missing.json"),
            "SWARMLY_SECURITY_REVIEW_PATHS": json.dumps(list(paths))}


GUARD = ["swarmly/telegram/guard.py"]


class SecurityGateTests(unittest.TestCase):
    def test_a_listed_path_needs_a_security_pass(self):
        with TemporaryDirectory() as tmp:
            why = mg.check("gh", ["pr", "merge", "547"], env(tmp, GUARD),
                           view=view([*comment()], files=GUARD))
        self.assertIsNotNone(why)
        self.assertIn("Security: pass", why)

    def test_a_security_pass_from_a_non_author_allows_the_merge(self):
        with TemporaryDirectory() as tmp:
            why = mg.check("gh", ["pr", "merge", "547"], env(tmp, GUARD),
                           view=view([*comment(security="pass")], files=GUARD))
        self.assertIsNone(why)

    def test_a_security_block_refuses(self):
        with TemporaryDirectory() as tmp:
            why = mg.check("gh", ["pr", "merge", "547"], env(tmp, GUARD),
                           view=view([*comment(security="block")], files=GUARD))
        self.assertIsNotNone(why)
        self.assertIn("Security: block", why)

    def test_the_authors_security_pass_is_not_counted(self):
        with TemporaryDirectory() as tmp:
            why = mg.check("gh", ["pr", "merge", "547"], env(tmp, GUARD),
                           view=view([*comment(who="DeepSeek", security="pass")],
                                     files=GUARD))
        self.assertIsNotNone(why)
        self.assertIn("Security: pass", why)

    def test_a_pr_outside_the_paths_needs_no_security(self):
        with TemporaryDirectory() as tmp:
            why = mg.check("gh", ["pr", "merge", "547"], env(tmp, GUARD),
                           view=view([*comment()], files=["README.md"]))
        self.assertIsNone(why)

    def test_a_standalone_security_pass_is_read(self):
        with TemporaryDirectory() as tmp:
            why = mg.check("gh", ["pr", "merge", "547"], env(tmp, GUARD),
                           view=view([*comment(), security_only("pass")], files=GUARD))
        self.assertIsNone(why)

    def test_a_standalone_security_block_refuses(self):
        with TemporaryDirectory() as tmp:
            why = mg.check("gh", ["pr", "merge", "547"], env(tmp, GUARD),
                           view=view([*comment(), security_only("block")], files=GUARD))
        self.assertIsNotNone(why)
        self.assertIn("Security: block", why)

    def test_an_unset_variable_means_the_default_list(self):
        with TemporaryDirectory() as tmp:
            bare = env(tmp, GUARD)
            del bare["SWARMLY_SECURITY_REVIEW_PATHS"]
            for path in (GUARD[0], ".github/workflows/ci.yml"):
                with self.subTest(path=path):
                    why = mg.check("gh", ["pr", "merge", "547"], bare,
                                   view=view([*comment()], files=[path]))
                    self.assertIsNotNone(why)
                    self.assertIn("Security: pass", why)

    def test_an_empty_list_disables_the_requirement(self):
        with TemporaryDirectory() as tmp:
            why = mg.check("gh", ["pr", "merge", "547"], env(tmp, []),
                           view=view([*comment()], files=GUARD))
        self.assertIsNone(why)


class SecurityConfigTests(unittest.TestCase):
    def test_the_default_covers_the_guard_and_the_pages(self):
        config = make_config()
        self.assertIn("swarmly/telegram/guard.py", config.security.review_paths)
        self.assertIn("swarmly/telegram/webui.py", config.security.review_paths)
        self.assertIn("swarmly/telegram/desk/**", config.security.review_paths)

    def test_the_default_covers_workflows(self):
        config = make_config()
        self.assertIn(".github/**", config.security.review_paths)
        # design §6.1: the protected paths too, not just the code that handles tokens.
        self.assertIn("SECURITY.md", config.security.review_paths)
        self.assertIn("swarmly/telegram/roles/**", config.security.review_paths)

    def test_the_list_can_be_overridden(self):
        config = make_config(security={"review_paths": ["docs/**", "auth/**"]})
        self.assertEqual(config.security.review_paths, ["docs/**", "auth/**"])

    def test_a_non_list_is_refused(self):
        with self.assertRaises(ConfigError):
            make_config(security={"review_paths": "docs/**"})


if __name__ == "__main__":      # pragma: no cover
    unittest.main()
