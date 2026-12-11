"""W2 (#623): a CI-only row is quiet until a ceiling, then names its check and head.

Owed rows outlived attention because the only blocker was CI: a 30-minute stall ladder
reminded a bot (or held a CI debtor's rung forever) while the run was still going. A CI row
now backs off until :data:`swarmly.telegram.owed_guard.CI_WAIT_MINUTES`, then raises one
coordinator alert that says exactly what is running -- ``ci py3.11 @<sha>`` -- and never treats
the wait as a merge authorization.
"""

from __future__ import annotations

import unittest

from swarmly.telegram import owed as ow
from swarmly.telegram import owed_guard as guard
from swarmly.telegram import wait_line

HEAD = "4030f133eaa6a5646afcfb79c1d73f4b6f4c8f3a"


def ci_row(**fields):
    fields.setdefault("kind", "ci")
    fields.setdefault("item", "#626")
    fields.setdefault("debtor", ow.CI)
    fields.setdefault("owes", "a result")
    fields.setdefault("head", HEAD)
    fields.setdefault("topic", "tg-1")
    fields.setdefault("updated_at", 1000.0)
    return ow.Row(**fields)


class TestTheQuietCIWait(unittest.TestCase):

    def test_a_ci_row_does_not_remind_before_the_ceiling(self):
        """The old ladder reminded (or held a rung) at 31 minutes; a running CI owes silence."""
        self.assertEqual(guard.stalls([ci_row()], now=1000.0 + 31 * 60, minutes=30), [])

    def test_the_ceiling_alert_names_the_check_and_the_short_head(self):
        row = wait_line.parse_line(f"WAIT ci #626 head {HEAD} check py3.11",
                                   topic="tg-1", at=1000.0)
        decided = guard.stalls([row], now=1000.0 + 61 * 60, minutes=30)
        self.assertEqual([stall.step for stall in decided], [guard.STALL_COORDINATOR])
        self.assertIn("ci py3.11 @4030f13", decided[0].text)
        self.assertIn("has not completed", decided[0].text)

    def test_an_unnamed_check_still_names_the_head(self):
        row = wait_line.parse_line(f"WAIT ci #626 head {HEAD}", topic="tg-1", at=1000.0)
        decided = guard.stalls([row], now=1000.0 + 61 * 60, minutes=30)
        self.assertEqual(len(decided), 1)
        self.assertIn("ci @4030f13", decided[0].text)

    def test_the_alert_is_a_wait_not_a_merge_authorization(self):
        row = wait_line.parse_line(f"WAIT ci #626 head {HEAD} check py3.11",
                                   topic="tg-1", at=1000.0)
        text = guard.stalls([row], now=1000.0 + 61 * 60, minutes=30)[0].text
        self.assertIn("not a merge", text)
        self.assertNotIn("merge it", text)

    def test_a_ci_row_escalates_to_the_admin_after_its_alert(self):
        row = ci_row(stalls=2)
        decided = guard.stalls([row], now=1000.0 + 61 * 60, minutes=30)
        self.assertEqual([stall.step for stall in decided], [guard.STALL_ADMIN])
        self.assertIn("admin", decided[0].text.lower())

    def test_a_non_ci_row_keeps_the_normal_reminder_cadence(self):
        fix = ci_row(kind="fix", debtor="DeepSeek", owes="a new head on #626")
        decided = guard.stalls([fix], now=1000.0 + 31 * 60, minutes=30)
        self.assertEqual([stall.step for stall in decided], [guard.STALL_REMINDER])

    def test_the_row_says_how_long_the_ci_has_run(self):
        row = wait_line.parse_line(f"WAIT ci #626 head {HEAD} check py3.11",
                                   topic="tg-1", at=1000.0)
        text = guard.stalls([row], now=1000.0 + 75 * 60, minutes=30)[0].text
        self.assertIn("75 minutes", text)


class TestTheCheckName(unittest.TestCase):

    def test_a_wait_ci_line_may_name_its_check(self):
        row = wait_line.parse_line(f"WAIT ci #626 head {HEAD} check py3.11",
                                   topic="tg-1", at=1000.0)
        self.assertEqual(row.check, "py3.11")
        self.assertEqual(row.head, HEAD)
        self.assertIn("py3.11", row.owes)
        self.assertNotIn("check", row.owes)          # the control token is not the debt

    def test_an_unnamed_ci_wait_has_no_check(self):
        row = wait_line.parse_line(f"WAIT ci #626 head {HEAD}", topic="tg-1", at=1000.0)
        self.assertEqual(row.check, "")
        self.assertEqual(row.owes, "a result")

    def test_the_check_round_trips_through_the_store(self):
        row = wait_line.parse_line(f"WAIT ci #626 head {HEAD} check py3.11",
                                   topic="tg-1", at=1000.0)
        again = ow.Row.from_dict(row.to_dict())
        self.assertEqual(again.check, "py3.11")
        self.assertEqual(again.id, row.id)


if __name__ == "__main__":
    unittest.main()
