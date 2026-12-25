"""The store must enforce the project lease's rules, not only the client (#669).

`lease/<key>` is anyone's to write (`keys.py`), and `ProjectLease.claim()` refused a steal
only on the bot that ran it: a misbehaving (or stopped, or quarantined) bot writing the key
directly could take a project's routing. The fold now refuses what the client would refuse —
a non-member's write, a claim in another bot's name, a same-term steal, and a higher term
while the current one is live — judged on the log itself, so every reader agrees.

Quarantine is not here: it is sticky channel state with a release event, so it stays in
#676 and the fold does not pretend to judge it.
"""

from __future__ import annotations

import unittest

from swarmly.state import keys as K
from swarmly.state.log import Entry, StateLog
from tests.test_state_store import op

PROJECT = "app"
MEMBERS = {"Claudebot": {"roles": ["coordinator"]},
           "Reasonix": {"roles": ["reviewer"]},
           "Codex": {"roles": ["developer"]}}


def project_record(pos=1, members=None, project=PROJECT):
    return op(pos, K.project(project), 0, "claudebot",
              {"repo": "org/app", "state": "active",
               "members": dict(MEMBERS if members is None else members)})


def claim(pos, writer, *, term=1, base=0, at=None, project=PROJECT, holder=None, ttl=600):
    return op(pos, K.lease(project), base, writer,
              {"holder": holder if holder is not None else writer, "term": term,
               "ttl": ttl, "project": project},
              term=term, at=at)


class ProjectLeaseFoldTests(unittest.TestCase):
    def log(self, *ops):
        log = StateLog()
        log.project_setup_writers[PROJECT] = {"claudebot"}
        log.add_all(list(ops))
        return log

    def test_a_non_member_cannot_write_the_projects_lease(self):
        log = self.log(project_record(1), claim(2, "claudebot", at=0))     # a member claimed
        log.add(claim(3, "deepseek", base=1, at=10))                        # not a member
        self.assertIn(3, log.rejected)
        self.assertIn("not a member", log.rejected[3])
        self.assertEqual(str(log.value(K.lease(PROJECT))["holder"]).lower(), "claudebot")

    def test_only_the_current_holder_may_renew(self):
        log = self.log(project_record(1), claim(2, "claudebot", at=0))
        log.add(claim(3, "reasonix", base=1, at=500))          # same term, another member
        self.assertIn(3, log.rejected)
        self.assertIn("not this bot's to renew", log.rejected[3])
        log.add(claim(4, "claudebot", base=1, at=500))         # the holder's renewal
        self.assertNotIn(4, log.rejected)
        entry = log.entries[K.lease(PROJECT)]
        self.assertEqual(entry.value["term"], 1)
        self.assertEqual(str(entry.value["holder"]).lower(), "claudebot")
        self.assertEqual(entry.at, 500.0)                      # the renewal is the later write

    def test_a_live_term_cannot_be_stolen_but_an_expired_one_can(self):
        log = self.log(project_record(1), claim(2, "claudebot", at=0))
        log.add(claim(3, "reasonix", term=2, base=1, at=100))
        self.assertIn(3, log.rejected)
        self.assertIn("still held", log.rejected[3])
        log.add(claim(4, "reasonix", term=2, base=1, at=601))  # the term lapsed
        self.assertNotIn(4, log.rejected)
        self.assertEqual(str(log.value(K.lease(PROJECT))["holder"]).lower(), "reasonix")

    def test_a_yielded_term_may_be_taken_by_the_next_bot(self):
        """The hand-back: a yielded claim keeps its term but is nobody's to renew (#643)."""
        log = self.log(project_record(1), claim(2, "claudebot", at=0))
        log.add(op(3, K.lease(PROJECT), 1, "claudebot",
                   {"holder": "claudebot", "term": 1, "ttl": 600, "project": PROJECT,
                    "yielded": True}, term=1, at=100))
        self.assertNotIn(3, log.rejected)
        log.add(claim(4, "reasonix", term=2, base=2, at=101))
        self.assertNotIn(4, log.rejected)
        self.assertEqual(str(log.value(K.lease(PROJECT))["holder"]).lower(), "reasonix")

    def test_a_yielded_term_cannot_be_renewed_by_its_old_holder(self):
        """The hand-back is a hand-back: after a yield the old holder takes the next term."""
        log = self.log(project_record(1), claim(2, "claudebot", at=0))
        log.add(op(3, K.lease(PROJECT), 1, "claudebot",
                   {"holder": "claudebot", "term": 1, "ttl": 600, "project": PROJECT,
                    "yielded": True}, term=1, at=100))
        self.assertNotIn(3, log.rejected)                 # the yield itself is the holder's
        log.add(claim(4, "claudebot", base=2, at=110))    # ... but it cannot renew it
        self.assertIn(4, log.rejected)
        self.assertIn("yielded", log.rejected[4])
        log.add(claim(5, "reasonix", term=2, base=2, at=111))
        self.assertNotIn(5, log.rejected)

    def test_an_expired_claim_cannot_renew_its_own_term(self):
        """A lapsed claim is free for anyone; its old holder must take the next term."""
        log = self.log(project_record(1), claim(2, "claudebot", at=0))
        log.add(claim(3, "claudebot", base=1, at=5000))       # the claim expired at 600
        self.assertIn(3, log.rejected)
        self.assertIn("expired", log.rejected[3])
        log.add(claim(4, "reasonix", term=2, base=1, at=5001))
        self.assertNotIn(4, log.rejected)
        self.assertEqual(str(log.value(K.lease(PROJECT))["holder"]).lower(), "reasonix")

    def test_a_ttl_above_the_cap_is_refused(self):
        """One member must not lock the project's routing for years with a huge ttl."""
        log = self.log(project_record(1))
        log.add(claim(2, "claudebot", at=0, ttl=10 ** 12))
        self.assertIn(2, log.rejected)
        self.assertIn("ttl", log.rejected[2])
        self.assertIsNone(log.value(K.lease(PROJECT)))
        log.add(claim(3, "claudebot", at=1, ttl=7200))        # the documented cap is fine
        self.assertNotIn(3, log.rejected)
        self.assertEqual(str(log.value(K.lease(PROJECT))["holder"]).lower(), "claudebot")

    def test_a_legacy_over_cap_ttl_is_read_at_the_cap(self):
        """A record written before the cap reads as lapsed at 7200 s, not 10800 s (#682)."""
        log = StateLog()
        log.entries[K.lease(PROJECT)] = Entry(
            value={"holder": "claudebot", "term": 1, "ttl": 10800, "project": PROJECT},
            version=1, term=1, writer="claudebot", pos=1, at=0.0)
        log.add(claim(2, "claudebot", base=1, at=8000))
        self.assertIn(2, log.rejected)
        self.assertIn("expired", log.rejected[2])

    def test_a_legacy_record_without_a_ttl_uses_the_default(self):
        """No ttl in the record reads as the 3600 s default, not as already expired."""
        log = StateLog()
        log.entries[K.lease(PROJECT)] = Entry(
            value={"holder": "claudebot", "term": 1, "project": PROJECT},
            version=1, term=1, writer="claudebot", pos=1, at=0.0)
        log.add(claim(2, "claudebot", base=1, at=1000))
        self.assertNotIn(2, log.rejected)

    def test_only_the_holder_may_release_and_a_stale_release_changes_nothing(self):
        log = self.log(project_record(1), claim(2, "claudebot", at=0))
        log.add(op(3, K.lease(PROJECT), 1, "reasonix", None, at=10))   # not the holder
        self.assertIn(3, log.rejected)
        self.assertIn("only the holder", log.rejected[3])
        self.assertEqual(str(log.value(K.lease(PROJECT))["holder"]).lower(), "claudebot")
        log.add(op(4, K.lease(PROJECT), 0, "claudebot", None, at=20))  # a stale base
        self.assertIn(4, log.rejected)
        self.assertIn("compare-and-set", log.rejected[4])
        self.assertEqual(str(log.value(K.lease(PROJECT))["holder"]).lower(), "claudebot")
        log.add(op(5, K.lease(PROJECT), 1, "claudebot", None, at=30))  # the holder releases
        self.assertNotIn(5, log.rejected)
        self.assertIsNone(log.value(K.lease(PROJECT)))

    def test_a_claim_in_another_bots_name_is_rejected(self):
        log = self.log(project_record(1),
                       claim(2, "claudebot", holder="Reasonix", at=0, base=0))
        self.assertIn(2, log.rejected)
        self.assertIn("another bot's name", log.rejected[2])

    def test_a_project_without_members_keeps_the_legacy_reading(self):
        log = self.log(project_record(1, members={}), claim(2, "deepseek", at=0))
        self.assertNotIn(2, log.rejected)          # not a blanket gate: no members, no rule
        self.assertEqual(str(log.value(K.lease(PROJECT))["holder"]).lower(), "deepseek")

    def test_other_lease_keys_and_the_swarm_lease_keep_working(self):
        log = StateLog()
        log.add(op(1, K.LEASE, 0, "deepseek",
                   {"holder": "DeepSeek", "term": 1, "ttl": 600}, term=1, at=0))
        log.add(claim(2, "deepseek", base=0, project="other", at=0))
        self.assertNotIn(1, log.rejected)
        self.assertNotIn(2, log.rejected)          # no record for "other": no member gate
        self.assertEqual(str(log.value(K.lease("other"))["holder"]).lower(), "deepseek")

    def test_an_existing_claim_survives_a_snapshot(self):
        log = self.log(project_record(1), claim(2, "claudebot", at=0))
        later = StateLog.from_snapshot(log.snapshot())
        self.assertEqual(str(later.value(K.lease(PROJECT))["holder"]).lower(), "claudebot")
        self.assertNotIn(2, later.rejected)


if __name__ == "__main__":      # pragma: no cover
    unittest.main()
