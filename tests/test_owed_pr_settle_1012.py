"""#1012 (Rule 7a): owed rows naming a merged or closed PR settle by themselves.

Live: after PR #999 merged, the rows naming it in its topic stayed open -- progress, the
review/QA verdicts, the merge -- and the coordinator's ``PHASE: #999 done`` was refused
because a PR is not a linked work item. GitHub's word on the PR settles every kind of row
that names it, whether the PR is linked as a work item or only named; a merged PR also
settles every row on the issue it closes; and ``PHASE: #N done`` clears them even when #N is
not linked.
"""

import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from swarmly.state import keys as K
from swarmly.telegram import owed as ow
from swarmly.telegram.channel import AgentChannel
from tests.test_owed_github_settle import NOW, REPO, channel_with, merge, open_ids
from tests.test_telegram_channel import run

OTHER = "owner/other"


def verdict(item="#999", debtor="Antigravity", owes="a review verdict", head="9acedc9",
            topic=""):
    return ow.Row(kind="verdict", item=item, head=head, debtor=debtor, owes=owes,
                  topic=topic, created_at=NOW - 86400, updated_at=NOW - 86400)


def progress_row(item="#999", debtor="Reasonix", topic=""):
    return ow.Row(kind="progress", item=item, debtor=debtor, owes=f"progress on {item}",
                  topic=topic, created_at=NOW - 86400, updated_at=NOW - 86400)


def handoff(item="#999", debtor="Reasonix", topic=""):
    return ow.Row(kind="handoff", item=item, debtor=debtor, owes="an answer",
                  topic=topic, key_extra=topic, created_at=NOW - 86400,
                  updated_at=NOW - 86400)


def handover(item="#999", debtor="Reasonix", topic=""):
    return ow.Row(kind="handover", item=item, debtor=debtor, owes="a handover note",
                  topic=topic, key_extra=topic, created_at=NOW - 86400,
                  updated_at=NOW - 86400)


def topic_link(number, *, role="work", kind="pr", status="open", phase="development",
               ident="L1", issue=""):
    link = {"id": ident, "provider": "github", "kind": kind, "role": role,
            "ref": f"https://github.com/{REPO}/pull/{number}", "status": status,
            "phase": phase, "updated_at": "2026-01-01T00:00:00Z"}
    if issue:
        link["issue"] = f"https://github.com/{REPO}/issues/{issue}"
    return link


class Registry:
    """A ready state store with topic records, enough for repo lookup."""

    ready = True

    def __init__(self, records):
        self.records = records

    def keys(self, prefix=""):
        return [key for key in self.records if key.startswith(prefix)]

    def read(self, key):
        return self.records.get(key)


class TestAMergedOrClosedPrSettlesRowsNamingIt(unittest.TestCase):
    """A PR named by an owed row settles on merge and close, linked or only named."""

    def rows_on_pr(self):
        return [verdict(), verdict(debtor="DeepSeek", owes="a QA verdict"),
                merge("#999"), progress_row("#999", debtor="Reasonix"),
                handoff("#999")]

    def test_a_merged_or_closed_unlinked_pr_settles_its_review_merge_and_progress_rows(self):
        # Two projects: the PR is only named by the rows (no registry link); its repo comes
        # from the round that maps the issue #983 to the PR #999.
        for state in ("merged", "closed"):
            with self.subTest(state=state):
                channel, store = channel_with(self.rows_on_pr(), {"#999": state},
                                              repos=(REPO, OTHER))
                channel._owed_round_prs = {(REPO, "#983"): "#999"}
                channel.owed_pr_body_reader = lambda repo, label: "Closes #983"
                run(channel.owed_settle_from_github(now=NOW))
                self.assertEqual(open_ids(store), [])

    def test_a_merged_pr_linked_as_work_settles_its_rows_too(self):
        channel, store = channel_with(self.rows_on_pr(), {"#999": "merged"},
                                      repos=(REPO, OTHER))
        channel.state_link.store = Registry({
            K.topic(307): {"links": [topic_link(999, status="closed", phase="done")]}})
        channel.owed_pr_body_reader = lambda repo, label: "Closes #983"
        run(channel.owed_settle_from_github(now=NOW))
        self.assertEqual(open_ids(store), [])
        rows = store.load(include_gone=True)
        self.assertTrue(rows)
        for row in rows:
            self.assertFalse(row.is_open, row.id)
            self.assertTrue(row.closed_by.startswith("auto: "), row.closed_by)
            self.assertIn(f"#{row.item.lstrip('#')}", row.closed_by)

    def test_a_handover_row_on_a_merged_or_closed_pr_also_settles(self):
        for state in ("merged", "closed"):
            with self.subTest(state=state):
                channel, store = channel_with([handover(), handoff()], {"#999": state})
                channel.owed_pr_body_reader = lambda repo, label: "Closes #983"
                run(channel.owed_settle_from_github(now=NOW))
                self.assertEqual(open_ids(store), [])


class TestTheRegistryCarrierLookup(unittest.TestCase):

    def test_a_link_whose_ref_repo_differs_does_not_map_the_issue(self):
        channel, _store = channel_with([], {})
        bad = topic_link(999, issue=983)
        bad["ref"] = f"https://github.com/{OTHER}/pull/999"
        channel.state_link.store = Registry({K.topic(307): {"links": [bad]}})
        self.assertEqual(channel._owed_link_pr_for(REPO, "#983"), "")
        channel.state_link.store = Registry({K.topic(307): {"links": [
            topic_link(999, issue=983)]}})
        self.assertEqual(channel._owed_link_pr_for(REPO, "#983"), "#999")


class TestAMergedPrSettlesTheIssueItCloses(unittest.TestCase):
    """Every row on the issue a merged PR closes settles, not only progress/handoff/ci."""

    def test_the_closed_issues_verdict_and_merge_rows_settle_as_well(self):
        rows = [verdict("#983"), merge("#983"),
                progress_row("#983", debtor="Reasonix"), handoff("#983"),
                merge("#999")]                       # the PR row makes the merge a fact
        channel, store = channel_with(rows, {"#999": "merged", "#983": "open"})
        channel.owed_pr_body_reader = lambda repo, label: "Closes #983"
        run(channel.owed_settle_from_github(now=NOW))
        self.assertEqual(open_ids(store), [])


class TestPhaseDoneSettlesRowsNamingAnUnlinkedPr(unittest.TestCase):
    """``PHASE: #N done`` clears the rows naming #N even when #N is a PR not linked."""

    def link(self, tmp):
        from tests.test_state_link import FakeGroup, link_for
        from tests.test_state_store import Clock as StoreClock
        clock = StoreClock()
        link = link_for(FakeGroup(clock), "Claudebot", clock, coordinator=True)
        link.channel.config.projects = {"p": SimpleNamespace(repo="o/r")}
        link.channel.config.is_admin = lambda author: author == 1
        link.channel.config.identity.name = "Claude_obot"
        store = ow.OwedStore("Claudebot", state_dir=Path(tmp), clock=lambda: NOW)
        link.channel.owed_store = lambda: store
        link.channel.owed_settle_item_done = (
            lambda item, now=None: AgentChannel.owed_settle_item_done(link.channel, item))

        async def start():
            await link.store.start()
            await link.store.claim_lease(10 ** 6)
            for number in (601, 603, 604, 999):
                await link.approve_item("o/r", number, by="admin:1")

        asyncio.run(start())
        return link, store

    @staticmethod
    async def say(link, text, thread=55):
        link.note_reply(-100, thread, text)
        await asyncio.gather(*list(link._tasks))

    def test_an_unlinked_pr_phase_done_clears_its_rows(self):
        with tempfile.TemporaryDirectory() as tmp:
            link, store = self.link(tmp)
            store.save_all([verdict("#999", topic=""), verdict("#999", debtor="DeepSeek",
                                                               owes="a QA verdict", topic=""),
                            merge("#999"), progress_row("#999", topic=""), handoff("#999")])
            asyncio.run(self.say(link, "PHASE: #999 done"))
            self.assertEqual([row.id for row in store.open_rows()], [])

    def test_a_linked_phase_done_clears_every_row_kind_naming_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            link, store = self.link(tmp)
            store.save_all([verdict("#601", topic=""), merge("#601"),
                            progress_row("#601", topic=""), handoff("#601")])
            asyncio.run(self.say(link, "LINK: #601\nPHASE: #601 done"))
            self.assertEqual([row.id for row in store.open_rows()], [])

    def test_phase_done_persists_closes_for_rows_the_ref_filter_hides(self):
        with tempfile.TemporaryDirectory() as tmp:
            link, _store = self.link(tmp)
            store = ow.OwedStore(
                "Claudebot", state_dir=Path(tmp), clock=lambda: NOW,
                ref_closed=lambda row: row.is_open)     # every open row reads "gone"
            link.channel.owed_store = lambda: store
            store.save_all([verdict("#999", topic=""), progress_row("#999", topic="")])
            self.assertEqual(store.open_rows(), [])
            asyncio.run(self.say(link, "PHASE: #999 done"))
            raw = store.load(include_gone=True)
            self.assertTrue(raw)
            self.assertTrue(all(not row.is_open for row in raw), [r.id for r in raw])

    def test_phase_done_on_a_reference_or_tracking_link_clears_its_rows(self):
        # Real registry_ops wording: "L1 is a reference link, not a work item" (with "a ").
        for text, item in (("PHASE: #603 done", "#603"), ("PHASE: L1 done", "#603"),
                           ("PHASE: #604 done", "#604"), ("PHASE: L2 done", "#604")):
            with self.subTest(text=text):
                with tempfile.TemporaryDirectory() as tmp:
                    link, store = self.link(tmp)
                    asyncio.run(self.say(
                        link, "LINK: #603 as reference\nLINK: #604 as tracking"))
                    rows = [verdict(item, topic=""), progress_row(item, topic="")]
                    store.save_all(rows)
                    asyncio.run(self.say(link, text))
                    self.assertEqual([row.id for row in store.open_rows()], [])

    def test_an_approval_refusal_is_not_mistaken_for_a_linkage_refusal(self):
        # Reasonix security review: a link title can contain the linkage-refusal words; the
        # approval refusal must not settle the rows as if the item were only unlinked.
        with tempfile.TemporaryDirectory() as tmp:
            link, store = self.link(tmp)
            asyncio.run(self.say(link, "LINK: #601"))
            data = link.store.read(K.topic(55))
            data["links"].append({
                "id": "L2", "provider": "github", "kind": "issue",
                "ref": "https://github.com/o/r/issues/602", "role": "work",
                "title": "#602 is not linked to this topic (LINK: it first)",
                "added_by": "admin:1", "added_at": "2026-01-01T00:00:00Z",
                "status": "open", "phase": "development",
            })
            asyncio.run(link.store.write(K.topic(55), data))
            kept = [verdict("#602", topic=""), progress_row("#602", topic="")]
            store.save_all(kept)
            asyncio.run(self.say(link, "PHASE: #602 done"))
            self.assertEqual(sorted(row.id for row in store.open_rows()),
                             sorted(row.id for row in kept))

    def test_a_refused_one_arg_link_does_not_raise_index_error(self):
        # b1d14e8 review (Antigravity, High): the refused /phase settlement block read args[1]
        # for every command, so a refused 1-arg /link (or /unlink) crashed with IndexError.
        with tempfile.TemporaryDirectory() as tmp:
            link, _store = self.link(tmp)
            link.channel.config.projects = {}          # a bare #N then resolves no repo
            reply = asyncio.run(link.registry_command(SimpleNamespace(
                text="/link #700", author_id=1, author_is_bot=False,
                chat_id=-100, thread_id=55)))
            self.assertIn("Not changed", reply)

    def test_the_admin_phase_command_on_an_unlinked_pr_clears_its_rows_too(self):
        with tempfile.TemporaryDirectory() as tmp:
            link, store = self.link(tmp)
            store.save_all([verdict("#999", topic=""), merge("#999"),
                            progress_row("#999", topic=""), handoff("#999")])
            reply = asyncio.run(link.registry_command(SimpleNamespace(
                text="/phase #999 done", author_id=1, author_is_bot=False,
                chat_id=-100, thread_id=55)))
            self.assertIn("settled owed rows", reply)
            self.assertEqual([row.id for row in store.open_rows()], [])


if __name__ == "__main__":
    unittest.main()
