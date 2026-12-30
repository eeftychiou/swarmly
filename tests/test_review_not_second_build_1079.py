"""Acceptance tests for #1079: review requests are not a second build, and a refusal
keeps the hand-off open while waking its sender once.

Driven through the public transport paths (handle_event, the coordinator's hand-off
mirror and owed rows), so the suite fails on assertions against the parent commit.
"""

from __future__ import annotations

import tempfile
import unittest

from tests.aio import run
from tests.test_build_record_1067 import (
    ADMIN_ID,
    BuildRecordCase,
    FakeGitHub,
    GROUP,
    HANDLES,
    ITEM,
    PR_REF,
    REPO,
    T1,
    topic_record,
)
from tests.test_telegram_channel import event


class ReviewNotSecondBuildTests(BuildRecordCase):
    def sent(self, alias="Codex"):
        return "\n".join(self.sent_texts(alias))

    def add_open_pr(self, *, number=55, url=PR_REF, branch="hermes/1067-build"):
        pr = {"number": number, "url": url, "title": "Fix #1067",
              "body": "Closes #1067", "headRefName": branch,
              "author": {"login": "efty-swarm-bot"}, "state": "OPEN"}
        gh = FakeGitHub(prs=[pr])
        for alias in ("Hermes", "Codex", "Antigravity"):
            self.channels[alias]._gh_client = gh
        return pr

    def mirror_from_coordinator(self, text, tid=T1, message_id=500):
        coord = self.channels["Claudebot"]
        coord.bot = object()
        coord._mirror_handoffs(text, GROUP, tid, message_id)

    def handoff_from(self, source, to, text, tid, message_id=100):
        ch = self.channels[to]
        ev = event(text, author_id=303, username=HANDLES[source], is_bot=True,
                   thread_id=tid, message_id=message_id)
        return run(ch.handle_event(ev))

    def deliver(self, source, target, rows, tid=T1, start_id=700):
        target_channel = self.channels[target]
        handle = HANDLES[source]
        for offset, row in enumerate(rows):
            run(target_channel.handle_event(event(
                row["text"], author_id=303, username=handle, is_bot=True,
                thread_id=tid, message_id=start_id + offset)))

    def test_re_review_request_with_fixed_word_starts_a_review_turn(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.start_swarm(tmp)
            self.handoff("Hermes", f"@HermesBot: build {ITEM}.", T1, 101)
            self.handoff(
                "Codex",
                f"@CodexBot: please re-review and QA PR #55 for {ITEM}. "
                "Check that the earlier findings are fixed.",
                T1, 102)
            self.assertEqual(len(self.adapters["Codex"].prompts), 1,
                             "a re-review request containing 'fixed' was refused")
            self.assertNotIn("not started", self.sent("Codex"))
            record = self.build_record("Hermes")
            self.assertIsNotNone(record)
            self.assertEqual(record.get("agent"), "Hermes",
                             "the reviewer took over the build record")

    def test_re_review_request_with_an_assign_line_starts_a_review_turn(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.start_swarm(tmp)
            self.handoff("Hermes", f"@HermesBot: build {ITEM}.", T1, 101)
            self.handoff(
                "Codex",
                f"ASSIGN: @Codex {ITEM} as reviewer\n"
                f"@CodexBot: please re-review and QA PR #55 for {ITEM}. "
                "Check that the earlier findings are fixed.",
                T1, 102)
            self.assertEqual(len(self.adapters["Codex"].prompts), 1)
            self.assertNotIn("not started", self.sent("Codex"))

    def test_review_and_qa_with_a_fix_move_note_starts_a_review_turn(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.start_swarm(tmp)
            self.handoff("Hermes", f"@HermesBot: build {ITEM}.", T1, 101)
            self.handoff(
                "Codex",
                f"@CodexBot: please review and QA PR #56 for parent {ITEM}. "
                "Note: the fix moves to slice 2.",
                T1, 102)
            self.assertEqual(len(self.adapters["Codex"].prompts), 1,
                             "a review/QA request mentioning a fix was refused")
            self.assertNotIn("not started", self.sent("Codex"))
            record = self.build_record("Hermes")
            self.assertEqual(record.get("agent"), "Hermes")

    def test_review_and_qa_with_an_assign_line_starts_a_review_turn(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.start_swarm(tmp)
            self.handoff("Hermes", f"@HermesBot: build {ITEM}.", T1, 101)
            self.handoff(
                "Codex",
                f"ASSIGN: @Codex {ITEM} as reviewer\n"
                f"@CodexBot: please review and QA PR #56 for parent {ITEM}. "
                "Note: the fix moves to slice 2.",
                T1, 102)
            self.assertEqual(len(self.adapters["Codex"].prompts), 1)
            self.assertNotIn("not started", self.sent("Codex"))

    def test_a_review_request_phrased_with_start_and_status_words(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.start_swarm(tmp)
            self.handoff("Hermes", f"@HermesBot: build {ITEM}.", T1, 101)
            self.handoff(
                "Codex",
                f"@CodexBot: please start the review of PR #55 for {ITEM}. "
                "Fixed and pushed already; the pull request is ready for QA.",
                T1, 102)
            self.assertEqual(len(self.adapters["Codex"].prompts), 1,
                             "a review request phrased with 'start' and 'fixed' was refused")
            self.assertNotIn("not started", self.sent("Codex"))

    def test_one_message_fix_to_one_bot_and_review_to_another(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.start_swarm(tmp)
            text = (f"@HermesBot: fix {ITEM}. "
                    "@CodexBot: review PR #55 and check that earlier findings are fixed.")
            self.handoff("Hermes", text, T1, 101)
            self.handoff("Codex", text, T1, 101)
            self.assertEqual(len(self.adapters["Hermes"].prompts), 1,
                             "the developer did not start its build")
            self.assertEqual(len(self.adapters["Codex"].prompts), 1,
                             "the reviewer was treated as a second builder")
            self.assertNotIn("not started", self.sent("Codex"))
            record = self.build_record("Hermes")
            self.assertIsNotNone(record)
            self.assertEqual(record.get("agent"), "Hermes")

    def test_a_second_developer_asked_to_build_is_still_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.start_swarm(tmp)
            self.handoff("Hermes", f"@HermesBot: build {ITEM}.", T1, 101)
            self.handoff("Codex", f"@CodexBot: please build {ITEM}.", T1, 102)
            self.assertEqual(len(self.adapters["Codex"].prompts), 0,
                             "a second developer built the same item")
            self.assertIn("not started", self.sent("Codex"))
            self.assertIn("Hermes", self.sent("Codex"))
            record = self.build_record("Hermes")
            self.assertEqual(record.get("agent"), "Hermes")

    def test_a_build_request_mentioning_review_still_goes_through_the_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.start_swarm(tmp)
            self.handoff("Hermes", f"@HermesBot: build {ITEM}.", T1, 101)
            self.handoff("Codex", f"@CodexBot: please build {ITEM} and review the PR.",
                         T1, 102)
            self.assertEqual(len(self.adapters["Codex"].prompts), 0)
            self.assertIn("not started", self.sent("Codex"))

    def test_unclear_role_with_another_bots_open_pr_is_a_reviewer(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.start_swarm(tmp)
            self.handoff("Hermes", f"@HermesBot: build {ITEM}.", T1, 101)
            self.add_open_pr()
            self.handoff("Codex", f"@CodexBot: PR #55 ({ITEM}) is ready for you.",
                         T1, 102)
            self.assertEqual(len(self.adapters["Codex"].prompts), 1,
                             "an unclear request on another bot's open PR was refused")
            self.assertNotIn("not started", self.sent("Codex"))

    def test_pull_request_review_request_is_not_a_build(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.start_swarm(tmp)
            self.handoff("Hermes", f"@HermesBot: build {ITEM}.", T1, 101)
            self.add_open_pr()
            self.handoff("Codex", f"@CodexBot: Pull request #55 for {ITEM} is ready for review.",
                         T1, 102)
            self.assertEqual(len(self.adapters["Codex"].prompts), 1,
                             "a bare 'pull request' review ask went through the build check")
            self.assertNotIn("not started", self.sent("Codex"))

    def test_start_the_code_or_pr_review_is_a_review_request(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.start_swarm(tmp)
            self.handoff("Hermes", f"@HermesBot: build {ITEM}.", T1, 101)
            self.handoff("Codex",
                         f"@CodexBot: please start the code review of PR #55 for {ITEM}.",
                         T1, 102)
            self.assertEqual(len(self.adapters["Codex"].prompts), 1,
                             "a 'start the code review' request was refused as a build")
            self.handoff("Codex",
                         f"@CodexBot: please start the PR review of PR #55 for {ITEM}.",
                         T1, 103)
            self.assertEqual(len(self.adapters["Codex"].prompts), 2,
                             "a 'start the PR review' request was refused as a build")
            self.assertNotIn("not started", self.sent("Codex"))

    def test_developer_senders_refusal_wake_does_not_reenter_build_gate(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.start_swarm(tmp)
            hermes = self.channels["Hermes"]
            request = "@CodexBot: build o/r#1069."
            hermes._mirror_handoffs(request, GROUP, T1, 500)
            key = (GROUP, T1, "Codex")
            before_rows = len(self.channels["Codex"]._test_sender.sent)
            self.handoff_from("Hermes", "Codex", request, T1, 501)
            self.assertEqual(len(self.adapters["Codex"].prompts), 0)
            rows = self.channels["Codex"]._test_sender.sent[before_rows:]
            wakes = [row["text"] for row in rows if "@HermesBot" in row["text"]]
            self.assertEqual(len(wakes), 1, f"expected one wake to Hermes, got: {rows}")
            hermes_before = len(hermes._test_sender.sent)
            hermes_prompts = len(self.adapters["Hermes"].prompts)
            self.deliver("Codex", "Hermes", rows, T1, 700)
            self.assertEqual(len(self.adapters["Hermes"].prompts) - hermes_prompts, 1,
                             "the developer sender did not get its wake turn")
            new_hermes = hermes._test_sender.sent[hermes_before:]
            self.assertEqual(new_hermes, [],
                             f"the wake re-entered the build gate: {new_hermes}")
            self.assertIn(key, hermes._pending_handoffs)

    def test_refusal_keeps_handoff_open_and_wakes_sender_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.start_swarm(tmp)
            coord = self.channels["Claudebot"]
            self.handoff("Hermes", f"@HermesBot: build {ITEM}.", T1, 101)
            self.assertEqual(len(self.adapters["Hermes"].prompts), 1)

            request = f"@CodexBot: build {ITEM}."
            self.mirror_from_coordinator(request, T1, 500)
            key = (GROUP, T1, "Codex")
            self.assertIn(key, coord._pending_handoffs)
            before_rows = len(self.channels["Codex"]._test_sender.sent)
            before_prompts = len(self.adapters["Claudebot"].prompts)

            self.handoff("Codex", request, T1, 501)
            self.assertEqual(len(self.adapters["Codex"].prompts), 0)
            rows = self.channels["Codex"]._test_sender.sent[before_rows:]
            wakes = [row["text"] for row in rows if "@Claude_obot" in row["text"]]
            self.assertEqual(len(wakes), 1, f"expected one wake, got: {rows}")
            self.assertIn("not started", wakes[0])
            self.assertIn("Next:", wakes[0])

            self.deliver("Codex", "Claudebot", rows, T1, 700)
            self.assertIn(key, coord._pending_handoffs,
                          "a refused start counted as an answer to the hand-off")
            open_rows = [row for row in coord.owed_store().load()
                         if row.kind == "handoff" and row.is_open]
            self.assertEqual(len(open_rows), 1,
                             "a refused start closed the owed hand-off row")
            self.assertEqual(len(self.adapters["Claudebot"].prompts) - before_prompts, 1,
                             "the sender did not get exactly one wake turn")
            prompt = self.adapters["Claudebot"].prompts[-1]
            self.assertIn("already building", prompt)
            self.assertIn("Next:", prompt)

            # The sender repeats the same request unchanged: no second wake, no loop.
            repeated_from = len(self.channels["Codex"]._test_sender.sent)
            self.handoff("Codex", request, T1, 502)
            repeat_rows = self.channels["Codex"]._test_sender.sent[repeated_from:]
            self.assertFalse([row for row in repeat_rows
                              if "@Claude_obot" in row["text"]],
                             "an unchanged repeat sent another wake")
            self.deliver("Codex", "Claudebot", repeat_rows, T1, 720)
            self.assertEqual(len(self.adapters["Claudebot"].prompts) - before_prompts, 1,
                             "repeating the refused request looped the sender")
            self.assertIn(key, coord._pending_handoffs)


if __name__ == "__main__":
    unittest.main()
