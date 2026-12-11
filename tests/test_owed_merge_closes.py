"""#622 (W1 of #620): a merged PR settles the item it *closes*, and a reopen re-opens it.

Live (Phases 2-4): rows on an issue kept reminding after the PR that closed it merged -- #612,
#616 and #618. GitHub's own rules decide which issue a PR closes: a closing keyword
(``Closes``/``Fixes``/``Resolves #N``) in the body of a PR that actually **merged**. A PR closed
without merging, or one that is only ``Part of #N``, settles nothing on #N. An issue closed on
GitHub settles its rows, and when it is reopened they are owed again.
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

    def test_merge_settles_progress_handoff_and_ci_of_the_closed_issue(self):
        # A stacked PR merged into its base: GitHub leaves #610 open, the work is in.
        rows = [merge("#618"), progress("#610"), handoff("#610"), ci("#610"), verdict("#610")]
        channel, store = with_bodies(rows, {"#618": "merged", "#610": "open"},
                                     {"#618": "Adds pause/resume.\n\nCloses #610"})
        run(channel.owed_settle_from_github(now=NOW))
        self.assertEqual(open_ids(store), [verdict("#610").id])
        closed = {row.id: row for row in store.load() if not row.is_open}
        for row in (progress("#610"), handoff("#610"), ci("#610")):
            self.assertIn("merged in #618", closed[row.id].closed_by)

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


if __name__ == "__main__":
    unittest.main()
