"""#622 (W1 of #620): a merged PR settles the item it *closes*, and a reopen re-opens it.

Live (Phases 2-4): rows on an issue kept reminding after the PR that closed it merged -- #612,
#616 and #618. GitHub's own rules decide which issue a PR closes: a closing keyword
(``Closes``/``Fixes``/``Resolves #N``) in the body of a PR that actually **merged**. A PR closed
without merging, or one that is only ``Part of #N``, settles nothing on #N. An issue closed on
GitHub settles its rows, and when it is reopened they are owed again. A merged PR that
**reverts** the one whose merge settled them (GitHub's ``Reverts owner/repo#M``) makes them
owed again too, even while the issue itself still reads closed.
"""

import unittest

from swarmly.telegram import owed as ow
from swarmly.telegram.channel import OWED_GITHUB_RECHECK_SECONDS
from tests.test_owed_github_settle import NOW, REPO, channel_with, merge, open_ids, progress
from tests.test_telegram_channel import run


def handoff(item, debtor="Antigravity"):
    return ow.Row(kind="handoff", item=item, debtor=debtor, owes=f"an answer on {item}",
                  created_at=NOW - 86400, updated_at=NOW - 86400)


def ci(item, head="9acedc9"):
    return ow.Row(kind="ci", item=item, head=head, debtor="CI", owes=f"CI on {item}",
                  created_at=NOW - 86400, updated_at=NOW - 86400)


def verdict(item, head="9acedc9"):
    return ow.Row(kind="verdict", item=item, head=head, debtor="Antigravity",
                  owes="a review verdict", created_at=NOW - 86400, updated_at=NOW - 86400)


class Bodies:
    def __init__(self, bodies):
        self.bodies = bodies
        self.asked = []

    def __call__(self, repo, label):
        self.asked.append((repo, label))
        return self.bodies.get(label)


def with_bodies(rows, states, bodies):
    channel, store = channel_with(rows, states)
    channel.owed_pr_body_reader = Bodies(bodies)
    return channel, store


class Reverts:
    """The merged revert PRs GitHub lists for a repo: ``(label, body, merged_at)``."""

    def __init__(self):
        self.merged = []
        self.asked = []

    def __call__(self, repo):
        self.asked.append(repo)
        return list(self.merged)


class TestClosingRefs(unittest.TestCase):

    def test_the_github_keywords_name_what_a_pr_closes(self):
        body = ("Closes #610. fixes #11, Resolved: #12\nPart of #620\nSee #13\n"
                "resolves owner/other#14")
        self.assertEqual(ow.closing_refs(body), ["#610", "#11", "#12"])

    def test_part_of_and_bare_mentions_close_nothing(self):
        self.assertEqual(ow.closing_refs("Part of #620. Follows #618 and closes nothing."), [])
        self.assertEqual(ow.closing_refs(""), [])
        self.assertEqual(ow.closing_refs(None), [])


class TestAMergedPrSettlesTheItemItCloses(unittest.TestCase):

    def test_merge_settles_every_row_of_the_closed_issue(self):
        # A stacked PR merged into its base: GitHub leaves #610 open, the work is in. Every
        # row naming #610 settles, the verdict included (#1012).
        rows = [merge("#618"), progress("#610"), handoff("#610"), ci("#610"), verdict("#610")]
        channel, store = with_bodies(rows, {"#618": "merged", "#610": "open"},
                                     {"#618": "Adds pause/resume.\n\nCloses #610"})
        run(channel.owed_settle_from_github(now=NOW))
        self.assertEqual(open_ids(store), [])
        closed = {row.id: row for row in store.load() if not row.is_open}
        for row in (progress("#610"), handoff("#610"), ci("#610"), verdict("#610")):
            self.assertEqual(closed[row.id].closed_by, f"auto: {REPO}#610 closed")

    def test_a_pr_closed_without_merging_settles_nothing_on_the_issue(self):
        rows = [merge("#618"), progress("#610"), handoff("#610")]
        channel, store = with_bodies(rows, {"#618": "closed", "#610": "open"},
                                     {"#618": "Closes #610"})
        run(channel.owed_settle_from_github(now=NOW))
        self.assertEqual(open_ids(store), sorted([progress("#610").id, handoff("#610").id]))

    def test_part_of_settles_nothing_on_the_parent(self):
        rows = [merge("#618"), progress("#611"), handoff("#611")]
        channel, store = with_bodies(rows, {"#618": "merged", "#611": "open"},
                                     {"#618": "Part of #611"})
        run(channel.owed_settle_from_github(now=NOW))
        self.assertEqual(open_ids(store), sorted([progress("#611").id, handoff("#611").id]))

    def test_an_issue_still_open_after_the_merge_does_not_reopen_its_rows(self):
        channel, store = with_bodies([merge("#618"), progress("#610")],
                                     {"#618": "merged", "#610": "open"},
                                     {"#618": "Fixes #610"})
        run(channel.owed_settle_from_github(now=NOW))
        run(channel.owed_settle_from_github(now=NOW + 2 * OWED_GITHUB_RECHECK_SECONDS))
        self.assertEqual(open_ids(store), [])


class TestAReopenOwesTheRowsAgain(unittest.TestCase):

    def test_an_issue_closed_then_reopened_reopens_its_rows(self):
        channel, store = with_bodies([progress("#610"), handoff("#610")],
                                     {"#610": "closed"}, {})
        run(channel.owed_settle_from_github(now=NOW))
        self.assertEqual(open_ids(store), [])
        channel.owed_item_reader.states["#610"] = "open"
        later = NOW + 2 * OWED_GITHUB_RECHECK_SECONDS
        run(channel.owed_settle_from_github(now=later))
        self.assertEqual(sorted(row.id for row in store.open_rows(now=later)),
                         sorted([progress("#610").id, handoff("#610").id]))

    def test_a_merged_pr_never_reopens(self):
        channel, store = with_bodies([merge("#252")], {"#252": "merged"}, {})
        run(channel.owed_settle_from_github(now=NOW))
        run(channel.owed_settle_from_github(now=NOW + 2 * OWED_GITHUB_RECHECK_SECONDS))
        self.assertEqual(open_ids(store), [])


R = OWED_GITHUB_RECHECK_SECONDS


class TestARevertOwesTheRowsAgain(unittest.TestCase):
    """#622 fix-first (Codex): a merged-then-reverted item owes its progress/hand-off/ci rows."""

    def setUp(self):
        self.admin_closed = ow.Row(kind="progress", item="#610", debtor="DeepSeek",
                                   owes="progress on #610", created_at=NOW - 86400,
                                   updated_at=NOW - 3600, state=ow.CLOSED,
                                   closed_by="dismissed by the admin")
        rows = [merge("#618"), merge("#640"), progress("#610"), handoff("#610"), ci("#610"),
                self.admin_closed]
        self.channel, self.store = with_bodies(
            rows, {"#618": "merged", "#640": "open", "#610": "closed"},
            {"#618": "Adds pause/resume.\n\nCloses #610", "#640": "Fixes #610 again"})
        self.reverts = Reverts()
        self.channel.owed_revert_reader = self.reverts
        run(self.channel.owed_settle_from_github(now=NOW))
        self.assertEqual(open_ids(self.store), [merge("#640").id])

    def owed_on_610(self, at):
        return sorted(row.id for row in self.store.open_rows(now=at) if row.item == "#610")

    def test_a_merged_revert_owes_the_rows_its_merge_settled(self):
        self.reverts.merged.append(("#630", "Reverts owner/swarmly#618", NOW + 60))
        later = NOW + 2 * R
        run(self.channel.owed_settle_from_github(now=later))
        self.assertEqual(self.owed_on_610(later),
                         sorted([progress("#610").id, handoff("#610").id, ci("#610").id]))
        rows = {row.id: row for row in self.store.load()}
        self.assertFalse(rows[merge("#618").id].is_open)       # the reverted PR stays merged
        self.assertFalse(rows[self.admin_closed.id].is_open)   # the admin's close stands

    def test_the_issue_still_closed_does_not_settle_them_again(self):
        self.reverts.merged.append(("#630", "Reverts owner/swarmly#618", NOW + 60))
        for beat in range(2, 8, 2):
            run(self.channel.owed_settle_from_github(now=NOW + beat * R))
        later = NOW + 8 * R
        self.assertEqual(len(self.owed_on_610(later)), 3)

    def test_a_new_merge_that_closes_the_item_settles_them_again(self):
        self.reverts.merged.append(("#630", "Reverts owner/swarmly#618", NOW + 60))
        run(self.channel.owed_settle_from_github(now=NOW + 2 * R))
        self.channel.owed_item_reader.states["#640"] = "merged"
        later = NOW + 4 * R
        run(self.channel.owed_settle_from_github(now=later))
        self.assertEqual(self.owed_on_610(later), [])
        closed = {row.id: row for row in self.store.load() if not row.is_open}
        self.assertEqual(closed[progress("#610").id].closed_by, f"auto: {REPO}#610 closed")

    def test_a_failed_save_does_not_lose_the_revert(self):
        # Codex at a679143: the revert was remembered as acted on before its rows were saved.
        self.reverts.merged.append(("#630", "Reverts owner/swarmly#618", NOW + 60))
        save_all = self.store.save_all

        def fail(rows):
            raise OSError("disk full")

        self.store.save_all = fail
        run(self.channel.owed_settle_from_github(now=NOW + 2 * R))
        self.store.save_all = save_all
        later = NOW + 4 * R
        run(self.channel.owed_settle_from_github(now=later))
        self.assertEqual(self.owed_on_610(later),
                         sorted([progress("#610").id, handoff("#610").id, ci("#610").id]))

    def test_a_stop_after_the_rows_are_saved_keeps_them_owed(self):
        # The rows were saved, the revert was not remembered: a restart acts on it again.
        self.reverts.merged.append(("#630", "Reverts owner/swarmly#618", NOW + 60))
        self.channel._owed_save_reverts = lambda: None
        run(self.channel.owed_settle_from_github(now=NOW + 2 * R))
        for name in ("_owed_revert_state", "_owed_reverts_scanned", "_owed_reverts_listed"):
            self.channel.__dict__.pop(name, None)             # a restart forgets them
        later = NOW + 4 * R
        run(self.channel.owed_settle_from_github(now=later))
        self.assertEqual(len(self.owed_on_610(later)), 3)

    def test_a_revert_of_another_pr_or_another_repo_owes_nothing(self):
        self.reverts.merged.append(("#630", "Reverts owner/swarmly#617", NOW + 60))
        self.reverts.merged.append(("#631", "Reverts owner/other#618", NOW + 60))
        later = NOW + 2 * R
        run(self.channel.owed_settle_from_github(now=later))
        self.assertEqual(self.owed_on_610(later), [])

    def test_rows_settled_after_the_revert_are_not_reopened_by_it(self):
        self.reverts.merged.append(("#630", "Reverts owner/swarmly#618", NOW - 7200))
        later = NOW + 2 * R
        run(self.channel.owed_settle_from_github(now=later))
        self.assertEqual(self.owed_on_610(later), [])


class TestTheRevertListing(unittest.TestCase):

    def test_github_merged_reverts_become_label_body_and_merge_time(self):
        class Client:
            def merged_reverts(self, repo):
                return [{"number": 630, "body": "Reverts owner/swarmly#618",
                         "mergedAt": "1970-01-24T03:33:20Z"},
                        {"number": 631, "body": "Reverts owner/swarmly#600", "mergedAt": None}]

        channel, _store = channel_with([], {})
        channel.owed_item_reader = None
        channel._github_client = lambda: Client()
        self.assertEqual(channel._owed_merged_reverts(REPO),
                         [("#630", "Reverts owner/swarmly#618", NOW)])


class TestRevertRefs(unittest.TestCase):

    def test_github_revert_bodies_name_the_reverted_pr(self):
        self.assertEqual(ow.reverted_prs("Reverts owner/swarmly#618", "owner/swarmly"), ["#618"])
        self.assertEqual(ow.reverted_prs("Reverts #618\nReverts #619", "owner/swarmly"),
                         ["#618", "#619"])
        self.assertEqual(ow.reverted_prs("Reverts owner/other#618", "owner/swarmly"), [])
        self.assertEqual(ow.reverted_prs("This does not revert #618", "owner/swarmly"), [])


if __name__ == "__main__":
    unittest.main()
