"""The approval card (#674): readable without a commit id, binding the exact head."""

from __future__ import annotations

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
        text = ac.render(request())
        self.assertIn("eeftychiou/swarmly#671", text)
        self.assertIn("667: a pending QA pass is not a QA pass", text)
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

    def test_a_local_only_request_has_no_approve_line(self):
        line = ac.fallback_line(request(number=0))
        self.assertIn("no PR", line)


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


class PushCheckReportTests(unittest.TestCase):
    def test_a_protected_refusal_fills_the_report(self):
        sys_path = None
        from swarmly.telegram import push_checks as pc

        def fake_git(*args):
            if args[:1] == ("merge-base",):
                return "base"
            if args[:1] == ("rev-list",):
                return "tip base head"
            if args[:1] == ("diff",):
                return "swarmly/telegram/roles/qa-tester.md\n"
            return ""
        data = {}
        found = pc.check(["refs/heads/main tip refs/heads/main base"], "coordinator",
                         "DeepSeek", fake_git, data=data)
        self.assertIsNotNone(found)
        self.assertEqual(found[0], "protected_path_unapproved")
        self.assertEqual(data.get("branch"), "main")
        self.assertEqual(data.get("head"), "tip")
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
