"""Acceptance tests for #1120 slice 1: PR link before the poll, admin lines, Depends on: none.

Driven through the coordinator reply and registry paths, never through new helpers, so the
tests fail on assertions against the parent commit.
"""

from __future__ import annotations

import tempfile
import unittest

from swarmly.state import keys as K
from tests.aio import run
from tests.test_joint_plans_1069 import REPO, TOPIC
from tests.test_pr_placement_route_1095 import (
    ISSUE,
    PR,
    PR_URL,
    FakeMetaClient,
    PrPlacementCase,
    issue_link,
)
from tests.test_refused_handoff_1057 import RefusedHandoffCase


class PrLinkBeforePollTests(PrPlacementCase):
    def test_link_and_phase_for_pr_referencing_topic_issue_are_accepted_before_poll(self):
        self.channels_for()

        async def go():
            # The issue is linked in the topic (coordinator LINK), not placed there by
            # the admin or home; the PR is not linked yet (the poll has not run).
            issue = issue_link(placement="", assignees=())
            issue.added_by = "Codex"
            issue.updated_by = "Codex"
            self.swarm_github("Codex", FakeMetaClient(
                author="efty-swarm-bot", body=f"Closes #{ISSUE}",
                number=PR, is_pr=True))
            store = await self.seed_case(links={TOPIC: [issue]}, approval_for_pr=False)
            await self.post_upgrade_approvals(store, ISSUE)
            codex = self.channels["Codex"]

            async def transfer():
                await store.release_lease()
                await codex.state_link.store.refresh()
                await codex.state_link.store.claim_lease(10 ** 6)
                await codex.state_link.store.refresh()

            await transfer()
            await self.send_lines(
                "Codex",
                f"LINK: {PR_URL} as work\nPHASE: {PR_URL} review",
                thread_id=TOPIC, message_id=950)
            posted = "\n".join(self.sent_texts("Codex"))
            self.assertNotIn("not placed", posted)
            self.assertNotIn("refused", posted.lower())
            self.assertIsNone(store.read(K.waiting(REPO, PR)),
                              "a request to home was recorded for the PR")
            self.assertIsNone(store.read(K.route(REPO, PR)),
                              "the PR was routed to home")
            links = [lk for lk in self.topic_links(store, TOPIC, PR_URL)
                     if str(lk.get("role") or "") == "work"]
            self.assertEqual(len(links), 1,
                             f"the PR was not linked: {posted}\n{links}")
            self.assertEqual(str(links[0].get("phase") or ""), "review",
                             f"the PHASE line was not applied: {links[0]}")

        run(go())


class AdminLineNotHeldTests(RefusedHandoffCase):
    def test_a_line_addressed_to_the_admin_is_not_held(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.start_swarm(tmp)
            coord = self.channels["Claudebot"]
            coord.config.identity.maintainer_username = "@efty"
            self.coordinator_reply(
                "LINK: #1069 as work\nASSIGN: @Hermes #1069 as developer\n"
                "@efty: please approve #1069\n"
                "@HermesBot: build o/r#1069")
            held = self.held()
            self.assertEqual([(h.get("peer"), h.get("number")) for h in held],
                             [("Hermes", 1069)], held)
            posted = self.sent("Claudebot")
            self.assertIn("@efty: please approve #1069", posted,
                          "the line addressed to the admin was dropped")
            self.assertNotIn("Held hand-off to @efty", posted)


class DependsNoneTests(unittest.TestCase):
    def test_depends_on_none_is_no_dependency_and_not_an_error(self):
        from swarmly.telegram.tracking import depends_on
        refs, err = depends_on("Depends on: none", "o/r")
        self.assertEqual((refs, err), ([], ""))
        refs, err = depends_on("Depends on: None.", "o/r")
        self.assertEqual((refs, err), ([], ""))
        refs, err = depends_on("Depends on: soon", "o/r")
        self.assertEqual(refs, [])
        self.assertIn("could not read", err)


if __name__ == "__main__":
    unittest.main()
