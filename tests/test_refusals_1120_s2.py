"""Acceptance tests for #1120 slice 2: grouped refusals, reviewer assignments, S1 follow-ups.

Driven through the coordinator reply and registry paths, never through new helpers, so the
tests fail on assertions against the parent commit.
"""

from __future__ import annotations

import tempfile
import unittest

from swarmly.state import approvals as approvals_mod
from swarmly.state import keys as K
from swarmly.state.records import Link, now_iso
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
from tests.test_build_record_1067 import T1
from tests.test_refused_handoff_1057 import RefusedHandoffCase


class PrLinkParentRoleTests(PrPlacementCase):
    def test_pr_referencing_issue_linked_only_as_reference_is_not_placed(self):
        self.channels_for()

        async def go():
            link = issue_link(placement="", assignees=())
            link.role = "reference"
            link.added_by = "Codex"
            link.updated_by = "Codex"
            self.swarm_github("Codex", FakeMetaClient(
                author="efty-swarm-bot", body=f"Closes #{ISSUE}",
                number=PR, is_pr=True))
            store = await self.seed_case(links={TOPIC: [link]}, approval_for_pr=False)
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
                thread_id=TOPIC, message_id=960)
            posted = "\n".join(self.sent_texts("Codex"))
            self.assertIn("not placed", posted)
            self.assertEqual(self.topic_links(store, TOPIC, PR_URL), [],
                             "the PR was linked although its parent is a reference link")
            self.assertIsInstance(store.read(K.waiting(REPO, PR)), dict)
            self.assertIsInstance(store.read(K.route(REPO, PR)), dict)

        run(go())


class DependsNoneMarkdownTests(unittest.TestCase):
    def test_depends_on_markdown_none_is_no_dependency(self):
        from swarmly.telegram.tracking import depends_on
        for body in ("Depends on: **none**", "Depends on: `none`",
                     "Depends on: *none*.", "Depends on: __none__"):
            with self.subTest(body=body):
                self.assertEqual(depends_on(body, "o/r"), ([], ""))


class ReviewerAssignOnLinkedRolesTests(RefusedHandoffCase):
    def _links(self):
        stamp = now_iso()
        tracking = Link(
            id="L1", provider="github", kind="issue",
            ref=f"https://github.com/{REPO}/issues/1069", role="tracking",
            title="#1069 Design", added_by="admin:1", added_at=stamp,
            updated_by="admin:1", updated_at=stamp)
        reference = Link(
            id="L2", provider="github", kind="pr",
            ref=f"https://github.com/{REPO}/pull/1070", role="reference",
            title="PR #1070", added_by="admin:1", added_at=stamp,
            updated_by="admin:1", updated_at=stamp)
        return tracking, reference

    def test_reviewer_assign_accepted_on_tracking_and_reference_links(self):
        with tempfile.TemporaryDirectory() as tmp:
            tracking, reference = self._links()
            self.start_swarm(tmp, topics=((T1, "Review design",
                                           (tracking, reference)),))
            coord = self.channels["Claudebot"]
            store = coord.state_link.store

            async def approve():
                await approvals_mod.record_approval(store, REPO, 1069, by="admin:1")
                await store.refresh()

            run(approve())
            self.coordinator_reply(
                "ASSIGN: @Codex L1 as reviewer\n"
                "ASSIGN: @Codex L2 as reviewer\n"
                "@CodexBot: please review #1069 and PR #1070",
                message_id=600)
            told = self.sent("Claudebot")
            self.assertNotIn("Registry refused", told)
            data = store.read(K.topic(T1)) or {}
            by_id = {str(lk.get("id")): lk for lk in data.get("links") or []}
            for lid in ("L1", "L2"):
                roles = [(a.get("agent"), a.get("as"))
                         for a in by_id[lid].get("assignees") or []]
                self.assertIn(("Codex", "reviewer"), roles, (lid, roles))
            rows = [row for row in self.open_handoff_rows("Claudebot")
                    if str(row.debtor).lower() == "codex"]
            self.assertTrue(rows, "no owed row opened for the review hand-off")

    def test_developer_still_needs_a_work_item_on_tracking_and_reference_links(self):
        with tempfile.TemporaryDirectory() as tmp:
            tracking, reference = self._links()
            self.start_swarm(tmp, topics=((T1, "Review design",
                                           (tracking, reference)),))
            coord = self.channels["Claudebot"]
            store = coord.state_link.store

            async def approve():
                await approvals_mod.record_approval(store, REPO, 1069, by="admin:1")
                await store.refresh()

            run(approve())
            self.coordinator_reply(
                "ASSIGN: @Hermes L1 as developer\n"
                "ASSIGN: @Hermes L2 as developer",
                message_id=601)
            data = store.read(K.topic(T1)) or {}
            by_id = {str(lk.get("id")): lk for lk in data.get("links") or []}
            for lid in ("L1", "L2"):
                self.assertEqual(by_id[lid].get("assignees") or [], [], lid)
            told = self.sent("Claudebot")
            self.assertIn("not a work item", told)


class GroupedRefusalNoticeTests(RefusedHandoffCase):
    def test_five_refusals_with_one_cause_give_one_line_and_one_turn(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.start_swarm(tmp)
            coord = self.channels["Claudebot"]
            briefs = []
            coord._run_own_task = (
                lambda text, chat, thread, name="": briefs.append(text))
            self.coordinator_reply(
                "LINK: #1069 as work\n"
                "@HermesBot: build o/r#1069\n"
                "@CodexBot: build o/r#1069\n"
                "@AntigravityBot: build o/r#1069\n"
                "@HermesBot: review o/r#1069",
                message_id=700)
            held = self.held()
            self.assertEqual(len(held), 4, held)
            notices = [row["text"] for row in coord._test_sender.sent
                       if "Registry refused" in row["text"]
                       or "Held hand-off" in row["text"]]
            self.assertTrue(notices, coord._test_sender.sent)
            lines = [ln for text in notices for ln in text.splitlines() if ln.strip()]
            self.assertEqual(len(lines), 1, notices)
            line = lines[0]
            self.assertIn("not approved", line.lower())
            self.assertIn("Approve", line)
            self.assertEqual(len(briefs), 1, briefs)

    def test_five_registry_refusals_for_different_items_same_cause_give_one_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.start_swarm(tmp)
            coord = self.channels["Claudebot"]
            briefs = []
            coord._run_own_task = (
                lambda text, chat, thread, name="": briefs.append(text))
            self.coordinator_reply(
                "\n".join(f"LINK: #{number} as work" for number in range(1069, 1074)),
                message_id=701)
            notices = [row["text"] for row in coord._test_sender.sent
                       if "Registry refused" in row["text"]]
            self.assertTrue(notices, coord._test_sender.sent)
            lines = [ln for text in notices for ln in text.splitlines() if ln.strip()]
            self.assertEqual(len(lines), 1, notices)
            self.assertIn("not approved", lines[0].lower())
            self.assertIn("Approve", lines[0])
            self.assertEqual(len(briefs), 1, briefs)


if __name__ == "__main__":
    unittest.main()
