"""Slice 2 of #1083: the coordinator and role texts and who checks what.

These files are read by every turn (and the docs by every reviewer), so the rules are
tested as text: no old "do not run reviews or subagent reviews yourself" sentence, the
reviewer subagent rules in coordinator/reviewer/qa/security roles, the same process in
``AGENTS.md`` §1, ``docs/ROLES.md`` and ``PROTOCOL.md`` §12, and the default cross-check
table with its one-review-verdict and design-review rules.
"""

from __future__ import annotations

import unittest
from pathlib import Path

from swarmly.telegram.roles import load_role

ROOT = Path(__file__).resolve().parent.parent


def flat_role(name: str) -> str:
    return " ".join(load_role(name).instructions.replace("*", "").split())


def flat_doc(text: str) -> str:
    return " ".join(text.replace("*", "").split())


def read(path: str) -> str:
    return (ROOT / path).read_text(encoding="utf-8")


class TestCoordinatorRule(unittest.TestCase):
    def setUp(self):
        self.coord = flat_role("coordinator")

    def test_the_old_no_reviews_sentence_is_gone(self):
        self.assertFalse("do not run reviews or subagent reviews yourself" in self.coord,
                         "old coordinator sentence still present")

    def test_reviews_run_only_through_the_reviewer_subagent(self):
        self.assertIn("never read a diff in the topic session", self.coord)
        self.assertIn("run a review only through the reviewer subagent", self.coord)
        self.assertIn("or a peer when Claude reviews are off", self.coord)

    def test_the_coordinator_does_not_overrule_the_verdict(self):
        self.assertIn("does not change or overrule the subagent's verdict", self.coord)
        self.assertIn("asks Antigravity", self.coord)

    def test_review_starts_once_ci_is_green_and_failures_hand_off(self):
        self.assertIn("starts the review once CI is green on the head, once per head", self.coord)
        self.assertIn("failed, timed-out or empty review counts for nothing", self.coord)
        self.assertIn("retry once", self.coord)
        self.assertIn("different bot for QA", self.coord)
        self.assertIn("say so in the topic", self.coord)


class TestRoleTexts(unittest.TestCase):
    def test_reviewer_subagent_rule(self):
        text = flat_role("reviewer")
        self.assertIn("pr-reviewer", text)
        self.assertIn("start fresh in your own checkout", text)
        self.assertIn("never the coordinator's opinion", text)
        self.assertIn("1,500 characters", text)
        self.assertIn("one review verdict", text)
        self.assertIn("does not change or overrule", text)
        self.assertIn("asks Antigravity", text)
        self.assertIn("QA verdict", text)
        self.assertIn("blocks when it fails", text)
        self.assertIn("Code enforces the reviewer's limits", text)

    def test_qa_role_does_not_write_a_second_review_verdict(self):
        text = flat_role("qa-tester")
        self.assertIn("pr-reviewer", text)
        self.assertIn("second verdict", text)
        self.assertIn("failing QA check blocks", text)
        self.assertIn("DeepSeek or Reasonix", text)
        self.assertIn("Antigravity", text)
        self.assertIn("stand-ins apply", text)

    def test_security_role_names_the_default_checkers(self):
        text = flat_role("security-reviewer")
        self.assertIn("Default security checkers", text)
        self.assertIn("DeepSeek/Reasonix", text)
        self.assertIn("Antigravity", text)
        self.assertIn("stand-ins apply", text)


class TestAgentsProcedure(unittest.TestCase):
    def setUp(self):
        text = read("AGENTS.md")
        self.section = flat_doc(text.split("## 1. Reviewing a pull request", 1)[1]
                                .split("## 2. After merging to main", 1)[0])

    def test_section_one_says_the_same_coordinator_rule(self):
        self.assertIn("never read a diff in the topic session", self.section)
        self.assertIn("run a review only through the reviewer subagent", self.section)
        self.assertIn("does not change or overrule", self.section)
        self.assertIn("asks Antigravity", self.section)
        self.assertIn("once CI is green on the head, once per head", self.section)
        self.assertIn("failed, timed-out or empty review counts for nothing", self.section)
        self.assertIn("retry once", self.section)
        self.assertIn("different bot for QA", self.section)

    def test_section_one_has_the_who_checks_what_table_and_design_rule(self):
        self.assertIn("Who checks what", self.section)
        self.assertIn("| DeepSeek or Reasonix | Claude (subagent) | Antigravity | Antigravity |",
                      self.section)
        self.assertIn("| Antigravity | Claude (subagent) | DeepSeek or Reasonix | "
                      "Claude (subagent) or the other builder |", self.section)
        self.assertIn("| Claude, in any session | Antigravity | DeepSeek or Reasonix | "
                      "Antigravity |", self.section)
        self.assertIn("Designs and plans", self.section)
        self.assertIn("before anything is built", self.section)
        self.assertIn("QA: fail", self.section)
        self.assertIn("frozen/offline stand-in", self.section)


class TestRolesDoc(unittest.TestCase):
    def setUp(self):
        self.text = flat_doc(read("docs/ROLES.md"))

    def test_roles_table_describes_the_new_coordinator_and_reviewer_rules(self):
        self.assertNotIn("no reviews of its own", self.text)
        self.assertIn("never reads a diff", self.text)
        self.assertIn("runs a review only through the reviewer subagent", self.text)
        self.assertIn("does not change or overrule", self.text)
        self.assertIn("asks Antigravity", self.text)
        self.assertIn("pr-reviewer", self.text)
        self.assertIn("second review verdict", self.text)

    def test_who_checks_what_table_and_design_rule(self):
        self.assertIn("Who checks what", self.text)
        self.assertIn("| DeepSeek or Reasonix | Claude (subagent) | Antigravity | Antigravity |",
                      self.text)
        self.assertIn("| Antigravity | Claude (subagent) | DeepSeek or Reasonix | "
                      "Claude (subagent) or the other builder |", self.text)
        self.assertIn("| Claude, in any session | Antigravity | DeepSeek or Reasonix | "
                      "Antigravity |", self.text)
        self.assertIn("Designs and plans", self.text)
        self.assertIn("before anything is built", self.text)
        self.assertIn("One bot owns the review verdict on a head", self.text)
        self.assertIn("QA: fail", self.text)
        self.assertIn("stand-in", self.text)

    def test_claude_subagent_rules_present(self):
        text = flat_doc(read("docs/ROLES.md"))
        self.assertIn("Claude's reviews run through a fresh `pr-reviewer` subagent", text)
        self.assertIn("never read a diff in the topic session", text)
        self.assertIn("once CI is green on the head, once per head", text)
        self.assertIn("does not change or overrule the subagent's verdict", text)


class TestProtocolSection12(unittest.TestCase):
    def setUp(self):
        self.text = flat_doc(read("docs/telegram/PROTOCOL.md")
                             .split("## 12. Shared role rules and control lines", 1)[1])

    def test_claude_review_subagent_rule(self):
        self.assertIn("Claude reviews through a subagent (#1083)", self.text)
        self.assertIn("never read a diff in the topic session", self.text)
        self.assertIn("run a review only through", self.text)
        self.assertIn("pr-reviewer", self.text)
        self.assertIn("does not change or overrule", self.text)
        self.assertIn("asks Antigravity", self.text)
        self.assertIn("once CI is green on the head, once per head", self.text)
        self.assertIn("failed, timed-out or empty review counts for nothing", self.text)
        self.assertIn("retry once", self.text)
        self.assertIn("different bot for QA", self.text)
        self.assertIn("say so in the topic", self.text)
        self.assertIn("One bot owns the review verdict on a head", self.text)
        self.assertIn("QA: fail", self.text)
        self.assertIn("With the setting off", self.text)

    def test_who_checks_what_and_design_rule(self):
        self.assertIn("Who checks what (#1083)", self.text)
        self.assertIn("| DeepSeek or Reasonix | Claude (subagent) | Antigravity | Antigravity |",
                      self.text)
        self.assertIn("| Antigravity | Claude (subagent) | DeepSeek or Reasonix | "
                      "Claude (subagent) or the other builder |", self.text)
        self.assertIn("| Claude, in any session | Antigravity | DeepSeek or Reasonix | "
                      "Antigravity |", self.text)
        self.assertIn("Designs and plans", self.text)
        self.assertIn("before anything is built", self.text)
        self.assertIn("stand-in rules apply", self.text)


if __name__ == "__main__":
    unittest.main()
