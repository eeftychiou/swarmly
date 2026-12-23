"""The approval card (#674): readable without a commit id, binding the exact head."""

from __future__ import annotations

import json
import unittest

from swarmly.telegram import approval_card as ac

HEAD = "95de3e0bc3af50ba13b6f3cf909c003e2519f40c"


def request(**kw):
    data = dict(repo="eeftychiou/swarmly", head=HEAD, branch="deepseek/671-gate",
                subject="667: a pending QA pass is not a QA pass", number=671,
                title="667: a pending QA pass is not a QA pass", author="DeepSeek",
                files=("swarmly/telegram/roles/qa-tester.md",), asked_by="DeepSeek")
    data.update(kw)
    return ac.Request(**data)


class RenderTests(unittest.TestCase):
    def test_the_card_reads_without_a_commit_id(self):
        from swarmly.github.monitor_text import safe_title
        text = ac.render(request())
        self.assertIn("eeftychiou/swarmly#671", text)
        self.assertIn(safe_title("667: a pending QA pass is not a QA pass"), text)
        self.assertIn("DeepSeek", text)
        self.assertIn("swarmly/telegram/roles/qa-tester.md", text)
        self.assertIn("Touches protected paths", text)
        self.assertIn("Why:", text)
        self.assertIn("`95de3e0`", text)             # the record detail, 7 chars
        self.assertNotIn(HEAD, text)                 # never the full sha to read or type

    def test_a_local_only_branch_has_a_card_without_a_pr(self):
        text = ac.render(request(number=0, title=""))
        self.assertIn("branch `deepseek/671-gate`", text)
        self.assertIn("No pull request", text)
        self.assertIn("`95de3e0`", text)

    def test_many_files_are_summarised(self):
        text = ac.render(request(files=tuple(f"dir/f{i}.py" for i in range(8))))
        self.assertIn("(+3 more)", text)


class ButtonTests(unittest.TestCase):
    def test_the_callback_round_trips_and_fits_telegram(self):
        data = ac.callback_data(request())
        self.assertEqual(ac.parse_callback(data), ac.callback_key("eeftychiou/swarmly", HEAD))
        self.assertLessEqual(len(data.encode()), 64)

    def test_a_foreign_callback_is_not_ours(self):
        self.assertIsNone(ac.parse_callback("ctl:bot.pause:Codex"))
        self.assertIsNone(ac.parse_callback("hello"))

    def test_the_fallback_line_names_the_short_head_only(self):
        line = ac.fallback_line(request())
        self.assertEqual(line, "/approve eeftychiou/swarmly#671 95de3e0")
        self.assertNotIn(HEAD, line)

    def test_a_local_only_request_says_what_to_do_instead(self):
        line = ac.fallback_line(request(number=0))
        self.assertIn("no PR", line)
        self.assertIn("open the PR", line)                  # actionable, not a dead end
        self.assertIn("/approve eeftychiou/swarmly#<N> 95de3e0", line)


class KeyboardTests(unittest.TestCase):
    def test_approve_and_dismiss_are_the_decision_row_and_view_pr_is_secondary(self):
        rows = ac.keyboard(request())
        self.assertEqual(len(rows), 2, rows)
        self.assertEqual([button["text"] for button in rows[0]],
                         ["\u2705 Approve", "\u2716\ufe0f Dismiss"])
        self.assertEqual(rows[0][0]["callback_data"], ac.callback_data(request()))
        self.assertEqual(rows[0][1]["callback_data"],
                         "ctl:approval_dismiss:" + request().key)
        self.assertEqual(rows[1], [{"text": "\U0001f517 View PR on GitHub",
                                    "url": "https://github.com/eeftychiou/swarmly/pull/671"}])

    def test_a_local_only_card_offers_approve_and_dismiss_without_a_dead_link(self):
        rows = ac.keyboard(request(number=0, title=""))
        self.assertEqual([button["text"] for button in rows[0]],
                         ["\u2705 Approve", "\u2716\ufe0f Dismiss"])
        self.assertEqual(len(rows), 1)

    def test_inactive_cards_lose_both_decisions_but_keep_the_view_link(self):
        for flag in ({"stale": True}, {"approved": True}, {"dismissed": True}):
            with self.subTest(flag=flag):
                rows = ac.keyboard(request(), **flag)
                callbacks = [button.get("callback_data")
                             for row in rows for button in row]
                self.assertEqual(callbacks, [None])          # only the URL button remains
                self.assertEqual(rows[0][0]["url"],
                                 "https://github.com/eeftychiou/swarmly/pull/671")

    def test_keyboard_omits_approve_when_allow_approve_is_false(self):
        req = ac.release_request("self:1", ["codex"])
        rows = ac.keyboard(req, allow_approve=False)
        texts = [button["text"] for row in rows for button in row]
        self.assertEqual(texts, [ac.DISMISS_LABEL])

    def test_a_dismissed_card_round_trips_through_its_file_form(self):
        card = ac.Card(request=request(), dismissed=True)
        again = ac.card_from_dict(ac.card_to_dict(card))
        self.assertTrue(again.dismissed)


class StaleTests(unittest.TestCase):
    def test_a_moved_head_makes_the_card_stale(self):
        card = ac.Card(request=request())
        self.assertTrue(card.stale_for("0" * 40))
        self.assertFalse(card.stale_for(HEAD))
        self.assertFalse(card.stale_for("95de3e0"))          # a short head is still the commit

    def test_the_bound_head_is_the_one_the_guard_held(self):
        card = ac.Card(request=request())
        self.assertEqual(card.request.short, "95de3e0")
        self.assertTrue(card.request.bound())
        self.assertIn(HEAD, card.request.binding)           # the full commit, not the branch

    def test_the_same_commit_is_the_same_card_and_another_sha_is_not(self):
        one = ac.Card(request=request())
        again = ac.Card(request=request(subject="a later push of the same commit"))
        self.assertEqual(one.key, again.key)                # update in place, no second approval
        moved = ac.Card(request=request(head="a" * 40))
        self.assertNotEqual(one.key, moved.key)
        self.assertTrue(one.stale_for("a" * 40))

    def test_a_local_only_request_is_bound_to_its_commit_too(self):
        self.assertTrue(request(number=0).bound())

    def test_a_card_round_trips_through_its_file_form(self):
        card = ac.Card(request=request(), chat_id=-1001234567890, thread_id=307,
                       message_id=501, posted_at=1000.0, stale=True,
                       extra={"moved_to": "a" * 40})
        again = ac.card_from_dict(ac.card_to_dict(card))
        self.assertEqual(again.request, card.request)
        self.assertEqual((again.chat_id, again.thread_id, again.message_id),
                         (card.chat_id, card.thread_id, card.message_id))
        self.assertTrue(again.stale)
        self.assertEqual(again.extra["moved_to"], "a" * 40)
        self.assertIsNone(ac.card_from_dict({"request": {"repo": "x/y"}}))


class ReleaseCardTests(unittest.TestCase):
    def test_a_release_card_round_trips_through_its_file_form(self):
        release = ac.release_request("g:1", ["codex", "hermes"], asked_by="Hermes",
                                     at=1000.0)
        card = ac.Card(request=release, chat_id=-1001234567890, message_id=501,
                       posted_at=1000.0)
        again = ac.card_from_dict(json.loads(json.dumps(ac.card_to_dict(card))))
        self.assertIsNotNone(again)
        self.assertEqual(again.request.kind, ac.RELEASE_KIND)
        self.assertEqual(again.request.event, "g:1")
        self.assertEqual(again.request.aliases, ("codex", "hermes"))
        self.assertEqual(again.request, release)

    def test_a_release_request_is_bound_only_with_an_event_and_aliases(self):
        self.assertTrue(ac.release_request("g:1", ["codex"]).bound())
        self.assertFalse(ac.release_request("", ["codex"]).bound())
        self.assertFalse(ac.release_request("g:1", []).bound())


class PushCheckReportTests(unittest.TestCase):
    def test_a_protected_refusal_fills_the_report(self):
        from swarmly.telegram import push_checks as pc

        pr_head = "95de3e0bc3af50ba13b6f3cf909c003e2519f40c"

        def fake_git(*args):
            if args[:1] == ("merge-base",):
                return "base"
            if args[:1] == ("rev-list",):
                return f"tip base {pr_head}"
            if args[:1] == ("diff",):
                return "swarmly/telegram/roles/qa-tester.md\n"
            return ""
        data = {}
        found = pc.check(["refs/heads/main tip refs/heads/main base"], "coordinator",
                         "DeepSeek", fake_git, data=data)
        self.assertIsNotNone(found)
        self.assertEqual(found[0], "protected_path_unapproved")
        self.assertEqual(data.get("branch"), "main")
        # #674: the approval binds the commit the guard refused -- the merged PR's head, which
        # is the commit `/approve` and the merge gate name -- not the merge tip that carried it.
        self.assertEqual(data.get("head"), pr_head)
        self.assertEqual(data.get("files"), ["swarmly/telegram/roles/qa-tester.md"])


class ReportTests(unittest.TestCase):
    def test_a_guard_report_becomes_a_request(self):
        built = ac.request_from_report({"repo": "eeftychiou/swarmly", "head": HEAD,
                                        "branch": "deepseek/671-gate",
                                        "files": ["swarmly/telegram/roles/qa-tester.md"]})
        self.assertIsNotNone(built)
        self.assertEqual(built.short, "95de3e0")
        self.assertEqual(built.files, ("swarmly/telegram/roles/qa-tester.md",))
        self.assertTrue(built.bound())          # any full commit can be approved

    def test_an_incomplete_report_is_dropped(self):
        self.assertIsNone(ac.request_from_report({"repo": "x/y"}))
        self.assertIsNone(ac.request_from_report(None))


if __name__ == "__main__":      # pragma: no cover
    unittest.main()


class GuardReportTests(unittest.TestCase):
    def test_the_guard_report_carries_repo_asker_and_subject(self):
        """#674: the card needs the repository and who asked, which only the wrapper knows."""
        import os
        from types import SimpleNamespace
        from unittest import mock

        from swarmly.telegram import guard

        seen = SimpleNamespace(stdout="667: a pending QA pass is not a QA pass\n",
                               returncode=0, stderr="")
        with mock.patch.object(guard.subprocess, "run", return_value=seen), \
                mock.patch.dict(os.environ, {"SWARMLY_ALIAS": "DeepSeek"}):
            data = guard._report_data(
                "protected_path_unapproved",
                {"branch": "main", "head": HEAD,
                 "files": ["swarmly/telegram/roles/qa-tester.md"]},
                "git@github.com:eeftychiou/swarmly.git", "git")
        self.assertEqual(data["repo"], "eeftychiou/swarmly")
        self.assertEqual(data["asked_by"], "DeepSeek")
        self.assertEqual(data["subject"], "667: a pending QA pass is not a QA pass")
        self.assertEqual(data["head"], HEAD)
        self.assertEqual(data["files"], ["swarmly/telegram/roles/qa-tester.md"])
        self.assertEqual(guard._repo_slug("/local/path/repo.git"), "")
