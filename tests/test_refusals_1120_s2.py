"""Acceptance tests for #1120 slice 2: grouped refusals, reviewer assignments, S1 follow-ups.

Driven through the coordinator reply and registry paths, never through new helpers, so the
tests fail on assertions against the parent commit.
"""

from __future__ import annotations

import tempfile
import unittest
from unittest import mock

from swarmly.state import approvals as approvals_mod
from swarmly.state import keys as K
from swarmly.state.records import Link, RecordError, now_iso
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
from tests.test_build_record_1067 import REPO as HANDOFF_REPO, T1
from tests.test_refused_handoff_1057 import RefusedHandoffCase


class PrLinkParentRoleTests(PrPlacementCase):
    def test_pr_referencing_issue_linked_as_reference_is_in_scope_and_placed(self):
        # #1132 rule 2: a reference link is still an item already in the topic, so a
        # swarm PR referencing it is in scope and placed here without asking home.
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
            self.assertNotIn("not placed", posted)
            self.assertNotIn("refused", posted.lower())
            links = [lk for lk in self.topic_links(store, TOPIC, PR_URL)
                     if str(lk.get("role") or "") == "work"]
            self.assertEqual(len(links), 1,
                             f"the PR was not linked: {posted}\n{links}")
            self.assertEqual(str(links[0].get("phase") or ""), "review")
            self.assertIsNone(store.read(K.waiting(REPO, PR)))
            self.assertIsNone(store.read(K.route(REPO, PR)))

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
            ref=f"https://github.com/{HANDOFF_REPO}/issues/1069", role="tracking",
            title="#1069 Design", added_by="admin:1", added_at=stamp,
            updated_by="admin:1", updated_at=stamp)
        reference = Link(
            id="L2", provider="github", kind="pr",
            ref=f"https://github.com/{HANDOFF_REPO}/pull/1070", role="reference",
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
                await approvals_mod.record_approval(store, HANDOFF_REPO, 1069, by="admin:1")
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
                self.assertEqual(by_id[lid].get("assignees") or [], [],
                                 f"{lid} kept work-only assignees")
                roles = [(a.get("agent"), a.get("as"))
                         for a in by_id[lid].get("reviewers") or []]
                self.assertIn(("Codex", "reviewer"), roles, (lid, roles))
                # Old bots ignore the new field and still load the record cleanly.
                legacy = dict(by_id[lid])
                legacy.pop("reviewers", None)
                old_link = Link.from_dict(legacy)
                self.assertEqual(old_link.assignees, [])
                # A non-work link with assignees stays invalid under the old rules.
                bad = dict(legacy, assignees=by_id[lid].get("reviewers"))
                with self.assertRaises(RecordError):
                    Link.from_dict(bad)
            rows = [row for row in self.open_handoff_rows("Claudebot")
                    if str(row.debtor).lower() == "codex"]
            self.assertTrue(rows, "no owed row opened for the review hand-off")

    def test_reviewer_assign_refused_after_approval_is_taken_back(self):
        for lid, number in (("L1", 1069), ("L2", 1070)):
            with self.subTest(lid=lid):
                with tempfile.TemporaryDirectory() as tmp:
                    tracking, reference = self._links()
                    self.start_swarm(tmp, topics=((T1, "Review design",
                                                   (tracking, reference)),))
                    coord = self.channels["Claudebot"]
                    store = coord.state_link.store

                    run(coord.state_link.deny_item(HANDOFF_REPO, number,
                                                   by="admin:1", source="card"))
                    self.coordinator_reply(
                        f"ASSIGN: @Codex {lid} as reviewer", message_id=610)
                    told = self.sent("Claudebot")
                    self.assertIn("not approved", told)
                    data = store.read(K.topic(T1)) or {}
                    link = next(lk for lk in data.get("links") or []
                                if lk.get("id") == lid)
                    self.assertEqual(link.get("reviewers") or [], [])
                    self.assertEqual(link.get("assignees") or [], [])

    def test_reviewer_on_tracking_link_moves_to_assignees_when_link_becomes_work(self):
        with tempfile.TemporaryDirectory() as tmp:
            tracking = self._links()[0]
            self.start_swarm(tmp, topics=((T1, "Review design", (tracking,)),))
            coord = self.channels["Claudebot"]

            async def approve():
                await coord.state_link.approve_item(HANDOFF_REPO, 1069,
                                                    by="admin:1", source="card")

            run(approve())
            self.coordinator_reply("ASSIGN: @Codex L1 as reviewer", message_id=602)
            self.coordinator_reply("LINK: #1069 as work", message_id=603)
            data = coord.state_link.store.read(K.topic(T1)) or {}
            link = next(lk for lk in data.get("links") or [] if lk.get("id") == "L1")
            self.assertEqual(link.get("role"), "work")
            self.assertEqual(link.get("reviewers") or [], [])
            roles = [(a.get("agent"), a.get("as"))
                     for a in link.get("assignees") or []]
            self.assertIn(("Codex", "reviewer"), roles, roles)

    def test_developer_still_needs_a_work_item_on_tracking_and_reference_links(self):
        with tempfile.TemporaryDirectory() as tmp:
            tracking, reference = self._links()
            self.start_swarm(tmp, topics=((T1, "Review design",
                                           (tracking, reference)),))
            coord = self.channels["Claudebot"]
            store = coord.state_link.store

            async def approve():
                await approvals_mod.record_approval(store, HANDOFF_REPO, 1069, by="admin:1")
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
            notices = [row["text"] for row in coord._test_sender.sent
                       if "Registry refused" in row["text"]]
            lines = [ln for text in notices for ln in text.splitlines() if ln.strip()]
            self.assertEqual(len(lines), 1, notices)
            self.assertIn("a reviewer can use a tracking or reference link; "
                          "a developer needs a work link", lines[0])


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
            self.assertIn("Approve #1069", line)
            self.assertNotIn("Approve #N", line)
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
            self.assertIn("Approve #1069", lines[0])
            self.assertNotIn("Approve #N", lines[0])
            self.assertEqual(len(briefs), 1, briefs)

    def test_two_titled_items_with_one_cause_give_one_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.start_swarm(tmp)
            coord = self.channels["Claudebot"]
            for number in (1069, 1070):
                run(coord.state_link.approve_item(HANDOFF_REPO, number,
                                                  by="admin:1", source="card"))
            self.coordinator_reply(
                "LINK: #1069 as work — Design A\n"
                "LINK: #1070 as work — Fix B", message_id=702)
            for number in (1069, 1070):
                run(coord.state_link.deny_item(HANDOFF_REPO, number,
                                               by="admin:1", source="card"))
            briefs = []
            coord._run_own_task = (
                lambda text, chat, thread, name="": briefs.append(text))
            self.coordinator_reply(
                "PHASE: #1069 review\nPHASE: #1070 review", message_id=703)
            notices = [row["text"] for row in coord._test_sender.sent
                       if "Registry refused" in row["text"]]
            self.assertTrue(notices, coord._test_sender.sent)
            lines = [ln for text in notices for ln in text.splitlines() if ln.strip()]
            self.assertEqual(len(lines), 1, notices)
            self.assertIn("Approve #1069 and #1070", lines[0])
            self.assertEqual(len(briefs), 1, briefs)


class RefusalNoticeUnitTests(unittest.TestCase):
    def test_open_work_and_tracked_in_topic_fold_into_one_line(self):
        from swarmly.telegram.refusal_notice import format_notice
        notice = format_notice(
            [("LINK: #200 as work", "o/r#200 is open work in «Other»")],
            [{"handle": "hermesbot", "peer": "Hermes", "label": "o/r#200",
              "reason": "o/r#200 is tracked in topic 42"}])
        self.assertEqual(len(notice.splitlines()), 1, notice)

    def test_different_not_approved_reasons_keep_separate_lines(self):
        from swarmly.telegram.refusal_notice import format_notice
        notice = format_notice([
            ("LINK: #1 as work",
             "o/r#1 is not approved: body names no parent"),
            ("LINK: #2 as work",
             "o/r#2 is not approved: parent #9 is not approved by the admin")])
        self.assertEqual(len(notice.splitlines()), 2, notice)

    def test_link_id_refusal_reads_item_number_from_reason(self):
        from swarmly.telegram.refusal_notice import format_notice
        notice = format_notice([
            ("LINK: L1 as work",
             "o/r#1069 (Design A) is not approved by the admin; only the admin's "
             "approval card or a Telegram message naming it approves an item")])
        self.assertIn("Approve #1069", notice)
        self.assertNotIn("Approve #N", notice)

    def test_unapproved_parent_is_the_approve_target(self):
        from swarmly.telegram.refusal_notice import format_notice
        notice = format_notice([
            ("LINK: #601 as work",
             "o/r#601 is not approved: parent #600 is not approved by the admin")])
        self.assertIn("Approve #600", notice)
        self.assertNotIn("Approve #601", notice)

    def test_reviewers_show_in_topic_search_and_assignees(self):
        from swarmly.telegram import topic_filter
        record = {"title": "Design topic", "links": [
            {"role": "reference", "title": "Design",
             "reviewers": [{"agent": "Codex", "as": "reviewer"}]}]}
        self.assertTrue(topic_filter.Filters(search="Codex").search_ok(record))
        self.assertEqual(topic_filter.assignees_of(record["links"][0]), ["Codex"])


class HeldReportTests(RefusedHandoffCase):
    def test_held_only_report_does_not_wake_the_sender(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.start_swarm(tmp)
            coord = self.channels["Claudebot"]
            holder = self.channels["Codex"]
            briefs = []
            coord._run_own_task = (
                lambda text, chat, thread, name="": briefs.append(text))

            async def transfer():
                await coord.state_link.store.release_lease()
                await holder.state_link.store.refresh()
                await holder.state_link.store.claim_lease(10 ** 6)
                await coord.state_link.store.refresh()

            run(transfer())
            self.coordinator_reply(
                "LINK: #1069 as work\nASSIGN: @Hermes #1069 as developer\n"
                "@HermesBot: build o/r#1069", message_id=720)
            self.assertEqual(len(self.held()), 1, self.held())
            self.assertEqual(briefs, [], "a held-only report woke the sender")
            notices = [row["text"] for row in coord._test_sender.sent
                       if "Held hand-off" in row["text"]]
            self.assertTrue(notices, coord._test_sender.sent)

    def test_held_handoff_released_when_reviewer_assigned_on_tracking_link(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.start_swarm(tmp)
            coord = self.channels["Claudebot"]
            store = coord.state_link.store
            self.coordinator_reply(
                "LINK: #1069 as tracking\n@CodexBot: review o/r#1069",
                message_id=721)
            self.assertEqual(len(self.held()), 1, self.held())

            run(coord.state_link.approve_item(HANDOFF_REPO, 1069, by="admin:1",
                                              source="card"))
            self.coordinator_reply(
                "LINK: #1069 as tracking\nASSIGN: @Codex L1 as reviewer",
                message_id=722)
            self.assertEqual(self.held(), [], self.held())
            delivered = [row["text"] for row in coord._test_sender.sent
                         if "@CodexBot: review o/r#1069" in row["text"]]
            self.assertEqual(len(delivered), 1, delivered)

    def test_held_handoff_released_when_reviewer_assigned_on_reference_link(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.start_swarm(tmp)
            coord = self.channels["Claudebot"]
            self.coordinator_reply(
                "LINK: #1070 as reference\nASSIGN: @Codex #1070 as developer\n"
                "@CodexBot: review PR #1070", message_id=723)
            self.assertEqual(len(self.held()), 1, self.held())
            self.coordinator_reply(
                "ASSIGN: @Codex #1070 as reviewer", message_id=724)
            self.assertEqual(self.held(), [], self.held())
            delivered = [row["text"] for row in coord._test_sender.sent
                         if "@CodexBot: review PR #1070" in row["text"]]
            self.assertEqual(len(delivered), 1, delivered)


class RefusalReportGuardTests(RefusedHandoffCase):
    def test_after_reply_failure_still_reports_and_never_posts_unfiltered(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.start_swarm(tmp)
            coord = self.channels["Claudebot"]
            briefs = []
            coord._run_own_task = (
                lambda text, chat, thread, name="": briefs.append(text))
            with mock.patch("swarmly.telegram.handoff_holds.refused_entries",
                            side_effect=RuntimeError("boom")):
                self.coordinator_reply(
                    "LINK: #1069 as work\n@HermesBot: build o/r#1069",
                    message_id=730)
            told = self.sent("Claudebot")
            self.assertIn("Registry refused", told)
            self.assertIn("LINK: #1069", told)
            self.assertNotIn("build o/r#1069", told,
                             "the reply reached peers unfiltered after a hold failure")
            self.assertEqual(len(briefs), 1, briefs)

    def test_a_failing_reporter_falls_back_once_without_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.start_swarm(tmp)
            coord = self.channels["Claudebot"]
            calls = []

            async def failing(*args, **kwargs):
                calls.append((args, kwargs))
                raise RuntimeError("reporter down")

            coord.state_link.report_refusals = failing
            self.coordinator_reply(
                "LINK: #1069 as work\n@HermesBot: build o/r#1069",
                message_id=731)
            self.assertEqual(len(calls), 1, calls)
            self.assertEqual(len(self.held()), 1, self.held())
            notices = [row["text"] for row in coord._test_sender.sent
                       if "Held hand-off" in row["text"]]
            self.assertEqual(len(notices), 1, notices)


if __name__ == "__main__":
    unittest.main()
