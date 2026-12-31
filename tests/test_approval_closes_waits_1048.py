"""Acceptance tests for #1048: approving an item closes the owed waits for that approval.

Driven through the real transport paths (WAIT lines, the coordinator's card, a typed
approval, GitHub inheritance and the beat) so the parent commit fails on assertions about the
open owed row, the Admin inbox entry and the bot's reply.
"""

from __future__ import annotations

import asyncio
import unittest

from swarmly.state import approvals as approvals_mod
from swarmly.telegram import owed as ow
from swarmly.telegram import topic_cards as cards_mod
from swarmly.telegram.owed import Row
from tests.aio import run
from tests.test_home_coordinator_983 import (ADMIN_ID, GROUP, HOME, ISSUE, REPO, TOPIC,
                                             HomeCase, TokenScripted)
from tests.test_telegram_channel import event
from tests.test_topic_cards import flatten

STAMP = "2026-12-25T00:00:00Z"


def _button(markup, needle):
    for label, data in flatten(markup):
        if needle.lower() in str(label).lower():
            return data
    return None


def approval_wait(number=ISSUE, repo=REPO, *, text="on approval of", topic=f"tg-{TOPIC}",
                  extra="tg-81#q1"):
    return Row(
        kind="admin", item=f"#{int(number)}", debtor=ow.ADMIN, owes=text,
        topic=topic, key_extra=extra, created_at=1000.0, updated_at=1000.0,
        opened_by=f"WAIT line in {topic} repo={repo}",
    )


class ApprovalFactTests(unittest.TestCase):
    """The pure rule: the approval fact matches the item, repository and question."""

    def test_an_approval_closes_an_approval_wait_for_that_repo(self):
        row = approval_wait()
        fact = ow.Fact(kind="approval", item=f"#{ISSUE}", repo=REPO)
        self.assertIsNotNone(ow.closes(row, fact))

    def test_another_repository_with_the_same_number_is_not_closed(self):
        row = approval_wait(repo="org/other")
        fact = ow.Fact(kind="approval", item=f"#{ISSUE}", repo=REPO)
        self.assertIsNone(ow.closes(row, fact))

    def test_a_different_admin_question_on_the_same_item_stays_open(self):
        row = approval_wait(text="on the ruling")
        fact = ow.Fact(kind="approval", item=f"#{ISSUE}", repo=REPO)
        self.assertIsNone(ow.closes(row, fact))

    def test_a_mixed_case_repo_still_matches_the_approval_and_merge_facts(self):
        row = approval_wait(repo="Org/App")
        approval = ow.Fact(kind="approval", item=f"#{ISSUE}", repo="org/app")
        self.assertIsNotNone(ow.closes(row, approval))
        merged = ow.Fact(kind="merge", item=f"#{ISSUE}", repo="ORG/APP")
        self.assertIsNotNone(ow.closes(row, merged))

    def test_closing_or_merging_the_item_ends_an_approval_wait_and_a_question(self):
        approval = approval_wait()
        question = approval_wait(text="on the ruling", extra="tg-81#q2")
        for kind in ("merge", "close"):
            with self.subTest(kind=kind):
                fact = ow.Fact(kind=kind, item=f"#{ISSUE}", repo=REPO)
                self.assertIsNotNone(ow.closes(approval, fact))
                # #1112: the end of the work closes every row keyed to the item, admin too.
                self.assertIsNotNone(ow.closes(question, fact))
                # A fact with no repository cannot tell two repos' questions apart.
                self.assertIsNone(ow.closes(question, ow.Fact(kind=kind,
                                                              item=f"#{ISSUE}")))
        fact = ow.Fact(kind="item_done", item=f"#{ISSUE}")
        self.assertIsNotNone(ow.closes(approval, fact))
        self.assertIsNone(ow.closes(question, fact))

    def test_a_merge_with_a_repo_does_not_close_another_repos_approval_wait(self):
        mine = approval_wait(repo=REPO)
        other = approval_wait(repo="org/other")
        fact = ow.Fact(kind="merge", item=f"#{ISSUE}", repo=REPO)
        self.assertIsNotNone(ow.closes(mine, fact))
        self.assertIsNone(ow.closes(other, fact))


class GitHubMergeClosesApprovalWaitTests(unittest.TestCase):
    def test_a_github_merge_or_close_ends_the_approval_wait_but_not_a_question(self):
        from tests.test_owed_github_settle import NOW as GH_NOW
        from tests.test_owed_github_settle import REPO as GH_REPO
        from tests.test_owed_github_settle import channel_with

        for state in ("merged", "closed"):
            with self.subTest(state=state):
                approval = approval_wait(number=999, repo=GH_REPO, topic="", extra="q1")
                question = approval_wait(number=999, repo=GH_REPO, text="on the ruling",
                                         topic="", extra="q2")
                channel, store = channel_with([approval, question], {"#999": state})
                run(channel.owed_settle_from_github(now=GH_NOW))
                rows = {row.id: row for row in store.load(include_gone=True)}
                self.assertFalse(rows[approval.id].is_open)
                self.assertFalse(rows[question.id].is_open)     # #1112: admin rows too


class TransportApprovalWaitTests(HomeCase):
    async def _ready(self, channel, *, inbox_tid=0):
        store = channel.state_link.store
        await store.claim_lease(10 ** 6)
        await self.seed_project(store)
        await store.refresh()
        channel._rebuild_router()
        if inbox_tid:
            channel.config.limits.admin_inbox_topic_id = inbox_tid
            channel.current_coordinator = lambda *a, **kw: "Hermes"
        return store

    def test_card_approval_closes_the_wait_written_by_another_bot(self):
        dev = self.make_channel("Codex", role="developer")
        home = self.make_channel("Hermes")
        self.start(dev, home)

        async def go():
            store = await self._ready(home)
            await self._ready(dev)
            dev.apply_wait_lines(
                f"WAIT admin approval of #{ISSUE} from admin",
                event("anything", chat_id=GROUP, thread_id=TOPIC, message_id=10))
            opened = [r for r in home.owed_store().load()
                      if r.kind == "admin" and r.item == f"#{ISSUE}"]
            self.assertTrue(opened and all(r.is_open for r in opened), opened)

            project = home.effective_projects()["app"]
            project.home_coordination = False
            await home.post_monitoring_card(
                project=project, kind=cards_mod.APPROVAL,
                items=[f"#{ISSUE} Fix login (issue)"],
                text="New GitHub items in app need approval.", repo=REPO,
                chat_id=GROUP, thread_id=HOME)
            approve = _button(home.bot.sent[-1]["reply_markup"],
                              f"Approve #{ISSUE}")
            self.assertIsNotNone(approve)
            await home.handle_topic_card_press(approve, ADMIN_ID)
            await self.drain(home)
            self.assertTrue(approvals_mod.is_approved(store, REPO, ISSUE))
            rows = [r for r in home.owed_store().load()
                    if r.kind == "admin" and r.item == f"#{ISSUE}"]
            self.assertTrue(rows)
            self.assertFalse(rows[0].is_open,
                             "the wait for the admin's approval stayed open after the card "
                             "approval")

        run(go())

    def test_approval_closes_only_matching_repo_and_approval_question(self):
        home = self.make_channel("Hermes")
        self.start(home)

        async def go():
            store = await self._ready(home)
            project = home.effective_projects()["app"]
            project.home_coordination = False
            store_ = home.owed_store()
            mine = approval_wait(extra="tg-81#q1")
            other = approval_wait(repo="org/other", extra="tg-81#q2")
            question = approval_wait(text="on the #12 ruling", extra="tg-81#q3")
            store_.save_all([mine, other, question])
            await home.post_monitoring_card(
                project=project, kind=cards_mod.APPROVAL,
                items=[f"#{ISSUE} Fix login (issue)"],
                text="New GitHub items in app need approval.", repo=REPO,
                chat_id=GROUP, thread_id=HOME)
            approve = _button(home.bot.sent[-1]["reply_markup"],
                              f"Approve #{ISSUE}")
            await home.handle_topic_card_press(approve, ADMIN_ID)
            await self.drain(home)
            rows = {r.id: r for r in home.owed_store().load()}
            self.assertFalse(rows[mine.id].is_open, rows[mine.id])
            self.assertTrue(rows[other.id].is_open,
                            "an approval in another repository closed this repo's wait")
            self.assertTrue(rows[question.id].is_open,
                            "a different admin question about the same item was closed")

        run(go())

    def test_typed_approval_closes_the_wait(self):
        home = self.make_channel("Hermes")
        self.start(home)

        async def go():
            await self._ready(home)
            home.apply_wait_lines(
                f"WAIT admin approval of #{ISSUE} from admin",
                event("anything", chat_id=GROUP, thread_id=TOPIC, message_id=10))
            await home.handle_event(event(
                f"Approve #{ISSUE}", author_id=ADMIN_ID, username="admin",
                is_bot=False, chat_id=GROUP, thread_id=TOPIC, message_id=11))
            await asyncio.sleep(0)
            self.assertTrue(approvals_mod.is_approved(
                home.state_link.store, REPO, ISSUE))
            rows = [r for r in home.owed_store().load()
                    if r.kind == "admin" and r.item == f"#{ISSUE}"]
            self.assertTrue(rows)
            self.assertFalse(rows[0].is_open,
                             "a typed approval did not close the approval wait")

        run(go())

    def test_closed_wait_removes_its_admin_inbox_entry(self):
        from tests.test_admin_inbox_links_1006 import RecordingBot
        home = self.make_channel("Hermes")
        home.bot = RecordingBot()
        self.start(home)

        async def go():
            store = await self._ready(home, inbox_tid=50)
            home.apply_wait_lines(
                f"WAIT admin approval of #{ISSUE} from admin",
                event("anything", chat_id=GROUP, thread_id=TOPIC, message_id=10))
            row = next(r for r in home.owed_store().open_rows()
                       if r.kind == "admin" and r.item == f"#{ISSUE}")
            await home._sync_admin_owed_card(now=self.clock())
            action = f"owed:{row.id}"
            self.assertIn(action, home._inbox_links)
            project = home.effective_projects()["app"]
            project.home_coordination = False
            await home.post_monitoring_card(
                project=project, kind=cards_mod.APPROVAL,
                items=[f"#{ISSUE} Fix login (issue)"],
                text="New GitHub items in app need approval.", repo=REPO,
                chat_id=GROUP, thread_id=HOME)
            markup = next(m["reply_markup"] for m in reversed(home.bot.sent)
                          if m.get("reply_markup"))
            approve = _button(markup, f"Approve #{ISSUE}")
            await home.handle_topic_card_press(approve, ADMIN_ID)
            await self.drain(home)
            self.assertNotIn(action, home._inbox_links,
                             "the closed wait left its Admin inbox entry behind")
            self.assertFalse([r for r in home.owed_store().open_rows()
                              if r.kind == "admin" and r.item == f"#{ISSUE}"])

        run(go())

    def test_beat_closes_waits_already_open_on_approved_items_with_no_turn(self):
        adapter = TokenScripted()
        home = self.make_channel("Hermes", adapter=adapter)
        self.start(home)

        async def go():
            store = await self._ready(home)
            home.apply_wait_lines(
                f"WAIT admin approval of #{ISSUE} from admin",
                event("anything", chat_id=GROUP, thread_id=TOPIC, message_id=10))
            await approvals_mod.record_approval(
                store, REPO, ISSUE, by="admin:1", source="card")
            await home._heartbeat_tick(now=self.clock())
            await self.drain(home)
            rows = [r for r in home.owed_store().load()
                    if r.kind == "admin" and r.item == f"#{ISSUE}"]
            self.assertTrue(rows)
            self.assertFalse(rows[0].is_open,
                             "an upgrade wait on an approved item stayed open after the beat")
            self.assertEqual(adapter.seen, [], "closing the wait started a model turn")

        run(go())

    def test_a_new_wait_for_an_already_approved_item_is_not_opened(self):
        home = self.make_channel("Hermes")
        self.start(home)

        async def go():
            store = await self._ready(home)
            await approvals_mod.record_approval(
                store, REPO, ISSUE, by="admin:1", source="card")
            said = home.apply_wait_lines(
                f"WAIT admin approval of #{ISSUE} from admin",
                event("anything", chat_id=GROUP, thread_id=TOPIC, message_id=10))
            self.assertIn(f"#{ISSUE}", said)
            self.assertIn("approved", said.lower())
            self.assertFalse([r for r in home.owed_store().load()
                              if r.kind == "admin" and r.item == f"#{ISSUE}"],
                             "a wait for approval was opened for an already approved item")

        run(go())


class GlobalInheritedApprovalTests(unittest.IsolatedAsyncioTestCase):
    async def test_link_time_inherited_approval_closes_the_wait(self):
        import tempfile
        from tests.test_issue_1014_admin_asked_work import REPO as LINK_REPO
        from tests.test_issue_1014_admin_asked_work import TOPIC as LINK_TOPIC
        from tests.test_issue_1014_admin_asked_work import drain, make_env

        with tempfile.TemporaryDirectory() as tmp:
            channel, client, _group, _sent = await make_env(tmp)
            await approvals_mod.record_approval(
                channel.state_link.store, LINK_REPO, 700, by="admin:1")
            row = approval_wait(number=701, repo=LINK_REPO, topic=f"tg-{LINK_TOPIC}",
                                extra=f"tg-{LINK_TOPIC}#q1")
            channel.owed_store().save_all([row])
            client.add(LINK_REPO, 701, author="test-bot", body="Part of #700")
            channel.state_link.note_reply(
                GROUP, LINK_TOPIC,
                "LINK: #701 as work\nASSIGN: @DeepSeek #701 as developer\n"
                "PHASE: #701 development")
            await drain(channel)
            self.assertTrue(approvals_mod.is_approved(
                channel.state_link.store, LINK_REPO, 701))
            rows = [r for r in channel.owed_store().load()
                    if r.kind == "admin" and r.item == "#701"]
            self.assertTrue(rows)
            self.assertFalse(rows[0].is_open,
                             "a link-time inherited approval did not close the wait")

    async def test_beat_closes_upgrade_wait_and_removes_inbox_entry(self):
        import tempfile
        from tests.test_admin_inbox_links_1006 import RecordingBot
        from tests.test_home_coordinator_983 import HomeCase

        case = HomeCase()
        case.setUp()
        try:
            home = case.make_channel("Hermes")
            home.bot = RecordingBot()

            async def go():
                store = home.state_link.store
                await store.start()
                await store.claim_lease(10 ** 6)
                await case.seed_project(store)
                await store.refresh()
                home._rebuild_router()
                home.config.limits.admin_inbox_topic_id = 50
                home.current_coordinator = lambda *a, **kw: "Hermes"
                home.apply_wait_lines(
                    f"WAIT admin approval of #{ISSUE} from admin",
                    event("anything", chat_id=GROUP, thread_id=TOPIC, message_id=10))
                row = next(r for r in home.owed_store().open_rows()
                           if r.kind == "admin" and r.item == f"#{ISSUE}")
                await home._sync_admin_owed_card(now=case.clock())
                action = f"owed:{row.id}"
                self.assertIn(action, home._inbox_links)
                await approvals_mod.record_approval(
                    store, REPO, ISSUE, by="admin:1", source="card")
                await home._heartbeat_tick(now=case.clock())
                await case.drain(home)
                self.assertFalse([r for r in home.owed_store().open_rows()
                                  if r.kind == "admin" and r.item == f"#{ISSUE}"])
                self.assertNotIn(action, home._inbox_links,
                                 "the beat left the closed wait's inbox entry behind")

            await go()
        finally:
            case.doCleanups()

    async def test_github_inherited_approval_closes_the_wait(self):
        import tempfile
        from tests.test_issue_approval_cards_971 import make_env

        with tempfile.TemporaryDirectory() as tmp:
            channel, watcher, client, _adapter, _group = await make_env(tmp)
            store = channel.state_link.store
            await approvals_mod.record_approval(store, REPO, 901, by="admin:1")
            row = approval_wait(number=903, extra="tg-42#q1", topic="tg-42")
            channel.owed_store().save_all([row])
            client.issues = [{
                "number": 903, "title": "child of 901",
                "body": "Part of #901\n\n\u2014 Claudebot",
                "author": {"login": "test-bot"},
                "url": f"https://github.com/{REPO}/issues/903",
            }]
            await watcher.poll_once()
            self.assertTrue(approvals_mod.is_approved(store, REPO, 903))
            rows = [r for r in channel.owed_store().load()
                    if r.kind == "admin" and r.item == "#903"]
            self.assertTrue(rows)
            self.assertFalse(rows[0].is_open,
                             "a GitHub inherited approval did not close the approval wait")


if __name__ == "__main__":
    unittest.main()
