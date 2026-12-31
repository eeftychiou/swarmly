"""Acceptance tests for #1112: the owed table closes itself, dedupes, prunes and says when
an ``OWED CLOSE:`` line matched nothing.

Driven through the transport and store paths so the parent commit fails on assertions about
the row state, the reason, the duplicate row, the pruned snapshot and the reply.
"""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path

from swarmly.state import keys as K
from swarmly.telegram import owed as ow
from swarmly.telegram.channel import OWED_GITHUB_RECHECK_SECONDS
from swarmly.telegram.state_link import StateLink
import tests.test_owed_on_store as _store_tests
import tests.test_topic_archive_1021 as _archive_tests
from tests.test_owed_github_settle import NOW, REPO, channel_with, progress
from tests.test_owed_on_store import row as store_row
from tests.test_telegram_channel import GROUP, make_channel, run

#: The ref the rows are keyed to when the test rows carry no ``repo`` of their own.
REF = f"{REPO}"


def admin_question(item="#252", topic="", debtor=ow.ADMIN, owes="an answer on the ruling",
                   key_extra="tg-1#qabc", **kw):
    kw.setdefault("created_at", NOW - 86400)
    kw.setdefault("updated_at", NOW - 86400)
    return ow.Row(kind="admin", item=item, debtor=debtor, owes=owes, topic=topic,
                  key_extra=key_extra, opened_by="a question to the admin", **kw)


class TestAutoCloseOnGitHubEnds(unittest.TestCase):
    def closed(self, store):
        return {row.id: row for row in store.load(include_gone=True)}

    def test_a_closed_issue_closes_every_row_keyed_to_it_including_an_admin_row(self):
        rows = [progress("#167", "Codex"),
                admin_question(item="#167", key_extra="tg-1#q167")]
        channel, store = channel_with(rows, {"#167": "closed"})
        run(channel.owed_settle_from_github(now=NOW))
        closed = self.closed(store)
        self.assertTrue(all(not row.is_open for row in closed.values()), closed)
        for row in closed.values():
            self.assertEqual(row.closed_by, f"auto: {REF}#167 closed", row.closed_by)

    def test_a_merged_pr_closes_with_merged_and_a_closed_pr_with_closed(self):
        rows = [progress("#252", "Codex"), admin_question(item="#252"),
                progress("#260", "Codex")]
        channel, store = channel_with(rows, {"#252": "merged", "#260": "closed"})
        run(channel.owed_settle_from_github(now=NOW))
        closed = self.closed(store)
        merged = [row for row in closed.values() if row.item == "#252"]
        closed_pr = [row for row in closed.values() if row.item == "#260"]
        self.assertEqual(len(merged), 2, closed)
        self.assertEqual(len(closed_pr), 1, closed)
        for row in merged:
            self.assertEqual(row.closed_by, f"auto: {REF}#252 merged", row.closed_by)
        self.assertEqual(closed_pr[0].closed_by, f"auto: {REF}#260 closed")

    def test_a_merged_pr_that_closes_an_issue_closes_the_issue_rows_as_closed(self):
        rows = [progress("#983", "Codex"), admin_question(item="#983"),
                progress("#999", "Codex")]
        channel, store = channel_with(rows, {"#999": "merged", "#983": "open"})
        channel.owed_pr_body_reader = lambda repo, label: "Closes #983"
        run(channel.owed_settle_from_github(now=NOW))
        closed = self.closed(store)
        issue_rows = [row for row in closed.values() if row.item == "#983"]
        self.assertEqual(len(issue_rows), 2, closed)
        for row in issue_rows:
            self.assertEqual(row.closed_by, f"auto: {REF}#983 closed", row.closed_by)
        pr_row = next(row for row in closed.values() if row.item == "#999")
        self.assertEqual(pr_row.closed_by, f"auto: {REF}#999 merged", pr_row.closed_by)

    def test_a_fact_with_no_repo_closes_no_admin_row_that_names_a_repo(self):
        one = admin_question(item="#12", repo="owner/one")
        two = admin_question(item="#12", repo="owner/two")
        ambiguous = ow.Fact(kind="close", item="#12")
        self.assertIsNone(ow.closes(one, ambiguous))
        self.assertIsNone(ow.closes(two, ambiguous))
        named = ow.Fact(kind="close", item="#12", repo="owner/one")
        self.assertIsNotNone(ow.closes(one, named))
        self.assertIsNone(ow.closes(two, named))


class TestTopicArchiveAutoClose(_archive_tests.ArchiveCase):
    def test_archiving_a_topic_closes_every_row_keyed_to_it(self):
        home = self.make_channel("Hermes")
        self.start(home)

        async def go():
            store = await self._ready(home)
            token = home._topic_token(GROUP, 81)
            owed_rows = [
                ow.Row(kind="progress", item="#12", debtor="Codex",
                       owes="progress on #12", topic=token,
                       created_at=self.clock() - 60,
                       updated_at=self.clock() - 60),
                ow.Row(kind="admin", item="#12", debtor=ow.ADMIN,
                       owes="an answer", topic=token, key_extra=f"{token}#q1",
                       opened_by="question: ship it? repo=org/app",
                       created_at=self.clock() - 60,
                       updated_at=self.clock() - 60),
            ]
            other = ow.Row(kind="progress", item="#13", debtor="Codex",
                           owes="progress on #13", topic="tg-999",
                           created_at=self.clock() - 60,
                           updated_at=self.clock() - 60)
            owed_store = home.owed_store()
            owed_store.save_all(owed_rows + [other])
            await home.state_link.sync_owed(store, self.clock())
            project = home.effective_projects()["app"]
            ok, _msg, _note = await home.archive_topic(
                81, by="admin:1", reason="all work is done",
                project=project, chat_id=GROUP)
            self.assertTrue(ok)
            rows = {row.id: row for row in owed_store.load(include_gone=True)}
            for row in owed_rows:
                self.assertFalse(rows[row.id].is_open, rows[row.id])
                self.assertEqual(rows[row.id].closed_by, f"auto: {token} archived")
            self.assertTrue(rows[other.id].is_open,
                            "a row in another topic was closed")

        run(go())


class TestTopicGoneAutoClose(unittest.TestCase):
    def test_a_closed_or_deleted_topic_closes_every_row_keyed_to_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel = make_channel()
            store = ow.OwedStore("Hermes", state_dir=Path(tmp) / "state")
            channel.owed_store = lambda: store
            rows = [
                ow.Row(kind="handoff", item="", debtor="Codex", owes="an answer",
                       topic="tg-77", key_extra="tg-77",
                       created_at=1000.0, updated_at=1000.0),
                ow.Row(kind="progress", item="#12", debtor="DeepSeek",
                       owes="progress", topic="tg-77",
                       created_at=1000.0, updated_at=1000.0),
                ow.Row(kind="admin", item="", debtor=ow.ADMIN, owes="an answer",
                       topic="tg-77", key_extra="tg-77#q1",
                       opened_by="question: ship it?",
                       created_at=1000.0, updated_at=1000.0),
                ow.Row(kind="handoff", item="", debtor="Codex", owes="an answer",
                       topic="tg-78", key_extra="tg-78",
                       created_at=1000.0, updated_at=1000.0),
            ]
            store.save_all(rows)
            self.assertEqual(channel.close_owed_for_gone_topic(GROUP, 77, "tg-77"), 3)
            saved = {row.id: row for row in store.load(include_gone=True)}
            for row in rows[:3]:
                self.assertFalse(saved[row.id].is_open, saved[row.id])
                self.assertEqual(saved[row.id].closed_by, "auto: tg-77 closed")
            self.assertTrue(saved[rows[3].id].is_open)

    def test_an_archived_close_on_an_unreadable_store_is_retried(self):
        with tempfile.TemporaryDirectory() as tmp:
            flags = {"ready": False}
            row = ow.Row(kind="progress", item="#12", debtor="DeepSeek",
                         owes="progress", topic="tg-77", created_at=1000.0,
                         updated_at=1000.0)

            def not_ready():
                raise RuntimeError("the state store is not ready")

            channel = make_channel()
            channel.owed_store = lambda: ow.OwedStore(
                "Hermes", state_dir=Path(tmp) / "state",
                shared=(lambda: [row]) if flags["ready"] else not_ready)
            channel._topic_token = lambda chat_id, thread_id: "tg-77"
            channel._place_key = lambda chat_id, thread_id: "tg-77"
            self.assertEqual(channel.close_owed_for_archived_topic(GROUP, 77), [])
            self.assertEqual(channel._pending_gone_closes(), {"tg-77": 77})
            flags["ready"] = True
            said = channel.retry_gone_topic_closes()
            self.assertEqual(len(said), 1, said)
            saved = channel.owed_store().load(include_gone=True)[0]
            self.assertFalse(saved.is_open, saved)
            self.assertEqual(saved.closed_by, "auto: tg-77 archived")

    def test_an_archived_close_remembers_the_place_key_when_the_topic_token_is_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            flags = {"ready": False}
            row = ow.Row(kind="progress", item="#12", debtor="DeepSeek",
                         owes="progress", topic="gen", created_at=1000.0,
                         updated_at=1000.0)

            def not_ready():
                raise RuntimeError("the state store is not ready")

            channel = make_channel()
            channel.owed_store = lambda: ow.OwedStore(
                "Hermes", state_dir=Path(tmp) / "state",
                shared=(lambda: [row]) if flags["ready"] else not_ready)
            channel._topic_token = lambda chat_id, thread_id: ""
            channel._place_key = lambda chat_id, thread_id: "gen"
            self.assertEqual(channel.close_owed_for_archived_topic(GROUP, 77), [])
            self.assertEqual(channel._pending_gone_closes(), {"gen": 77})
            flags["ready"] = True
            self.assertEqual(len(channel.retry_gone_topic_closes()), 1)
            saved = channel.owed_store().load(include_gone=True)[0]
            self.assertFalse(saved.is_open, saved)
            self.assertEqual(saved.closed_by, "auto: gen archived")


class TestWaitDeduplication(unittest.TestCase):
    def channel(self, tmp):
        from tests.test_telegram_channel import make_config
        channel = make_channel(make_config(
            projects={"app": {"repo": "org/app", "topics": [307]},
                      "one": {"repo": "org/one", "topics": []},
                      "two": {"repo": "org/two", "topics": []}}))
        channel.bot = object()
        store = ow.OwedStore("Hermes", state_dir=Path(tmp), clock=lambda: 1000.0)
        channel.owed_store = lambda: store
        channel.topics.remember(GROUP, 307, "round 5.5")
        return channel, store

    def event(self):
        from tests.test_telegram_channel import event
        return event("anything", chat_id=GROUP, thread_id=307, message_id=90)

    def test_a_repeated_wait_updates_one_row_instead_of_adding_a_second(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel, store = self.channel(tmp)
            channel.apply_wait_lines(
                "First.\nWAIT review #191 head e326779 from Reasonix", self.event())
            channel.apply_wait_lines(
                "Again.\nWAIT review #191 head e326779 from Reasonix", self.event())
            rows = store.load(include_gone=True)
            self.assertEqual([r.id for r in rows],
                             ["verdict:org/app#191@e326779:Reasonix"])
            self.assertTrue(rows[0].is_open)

    def test_a_new_head_updates_an_older_open_wait_row_without_a_duplicate(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel, store = self.channel(tmp)
            # A row opened by the round sweep names no topic; the WAIT in the topic is the
            # same owner, ref and kind, so it must replace that debt rather than add one.
            earlier = ow.Row(kind="verdict", item="#191", head="e326779",
                             debtor="Reasonix", owes="a review verdict",
                             created_at=900.0, updated_at=900.0,
                             flag="unreachable", wakes=2, lifetime_wakes=2,
                             stalls=1, escalated=True, woken="old", observed="no")
            store.save_all([earlier])
            channel.apply_wait_lines(
                "New head.\nWAIT review #191 head a1b2c3d from Reasonix", self.event())
            open_rows = store.open_rows()
            self.assertEqual(len(open_rows), 1, open_rows)
            self.assertEqual(open_rows[0].head, "a1b2c3d")
            self.assertEqual(open_rows[0].flag, "")
            self.assertEqual((open_rows[0].wakes, open_rows[0].stalls,
                              open_rows[0].escalated, open_rows[0].woken),
                             (0, 0, False, ""))
            saved = {row.id: row for row in store.load(include_gone=True)}
            self.assertFalse(saved[earlier.id].is_open)
            self.assertTrue(open_rows[0].is_open)

    def test_two_different_admin_questions_on_one_item_stay_two_rows(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel, store = self.channel(tmp)
            channel.apply_wait_lines(
                "Two questions.\nWAIT answer on approval of #12\n"
                "WAIT answer on which name for #12", self.event())
            open_rows = store.open_rows()
            self.assertEqual(len(open_rows), 2, open_rows)
            self.assertEqual({r.item for r in open_rows}, {"#12"})
            self.assertEqual(len({r.id for r in open_rows}), 2)
            # The same question asked again is one debt (#209).
            channel.apply_wait_lines(
                "Again.\nWAIT answer on approval of #12", self.event())
            self.assertEqual(len(store.open_rows()), 2)

    def test_a_legacy_row_without_a_repo_is_updated_by_a_wait_that_names_one(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel, store = self.channel(tmp)
            legacy = ow.Row(kind="verdict", item="#191", head="e326779",
                            debtor="Reasonix", owes="a review verdict",
                            topic=channel.topics.context(GROUP, 307),
                            created_at=900.0, updated_at=900.0)
            store.save_all([legacy])
            channel.apply_wait_lines(
                "Updated.\nWAIT review #191 head e326779 from Reasonix", self.event())
            rows = store.load(include_gone=True)
            self.assertEqual(len(rows), 1, rows)
            self.assertEqual(rows[0].state, "open")
            self.assertEqual(rows[0].created_at, 900.0)

    def test_the_same_number_in_two_repos_stays_two_rows(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel, store = self.channel(tmp)
            channel.apply_wait_lines(
                "Two repos.\nWAIT progress org/one#191 from Reasonix\n"
                "WAIT progress org/two#191 from Reasonix", self.event())
            open_rows = store.open_rows()
            self.assertEqual(len(open_rows), 2, open_rows)
            self.assertEqual({r.repo for r in open_rows}, {"org/one", "org/two"})


class TestClosedRowsLeaveTheStore(unittest.TestCase):
    def test_a_closed_row_is_pruned_from_both_keys_after_retention(self):
        base = _store_tests.StoreModeLinkTests()
        clock, claude, deepseek = base.links()
        with tempfile.TemporaryDirectory() as tmp:
            claude_store = base.holding(claude, tmp, "c")
            deepseek_store = base.holding(deepseek, tmp, "d")

            async def go():
                await claude.store.start()
                await deepseek.store.start()
                opened = store_row("#12", "deepseek", "claudebot")
                opened.created_at = opened.updated_at = clock()
                deepseek_store().save(opened)
                await deepseek.sync_owed(deepseek.store, clock())
                await claude.store.refresh()

                closed = store_row("#12", "deepseek", "claudebot", state="closed")
                closed.created_at = opened.created_at
                closed.updated_at = clock()
                claude_store().save(closed)
                await claude.sync_owed(claude.store, clock())
                # The other bot syncs before anything is pruned: its stale open copy goes.
                await deepseek.store.refresh()
                await deepseek.sync_owed(deepseek.store, clock())

                clock.t += 3 * 3600.0
                await claude.store.refresh()
                await deepseek.store.refresh()
                await claude.sync_owed(claude.store, clock())
                await deepseek.sync_owed(deepseek.store, clock())
                claude_rows = claude.store.read("agent/claudebot/owed")["rows"]
                deepseek_rows = deepseek.store.read("agent/deepseek/owed")["rows"]
                return claude_rows, deepseek_rows
            claude_rows, deepseek_rows = asyncio.run(go())
        self.assertEqual(claude_rows, [])
        self.assertEqual(deepseek_rows, [])

    def test_a_github_closed_row_leaves_the_snapshot_but_stays_local_for_reopen(self):
        base = _store_tests.StoreModeLinkTests()
        clock, claude, deepseek = base.links()
        with tempfile.TemporaryDirectory() as tmp:
            claude_store = base.holding(claude, tmp, "c")
            deepseek_store = base.holding(deepseek, tmp, "d")

            async def go():
                await claude.store.start()
                await deepseek.store.start()
                closed = store_row("#12", "deepseek", "claudebot", state="closed")
                closed.closed_by = "auto: org/app#12 closed"
                closed.created_at = clock() - 7200
                closed.updated_at = clock()
                claude_store().save(closed)
                await claude.sync_owed(claude.store, clock())
                clock.t += 2 * 3600.0
                await claude.store.refresh()
                await claude.sync_owed(claude.store, clock())
                published = claude.store.read("agent/claudebot/owed")["rows"]
                local = [r for r in claude_store().load(include_gone=True)
                         if r.item == "#12"]
                return published, [(r.state, r.closed_by) for r in local]
            published, local = asyncio.run(go())
        self.assertEqual(published, [])
        self.assertEqual(local, [("closed", "auto: org/app#12 closed")])

    def test_max_age_days_zero_keeps_a_github_closed_row_local_after_the_prune(self):
        base = _store_tests.StoreModeLinkTests()
        clock, claude, deepseek = base.links()
        claude.channel.max_age_days = lambda: 0.0
        with tempfile.TemporaryDirectory() as tmp:
            claude_store = base.holding(claude, tmp, "c")

            async def go():
                await claude.store.start()
                closed = store_row("#12", "deepseek", "claudebot", state="closed")
                closed.closed_by = "auto: org/app#12 closed"
                closed.created_at = clock() - 7200
                closed.updated_at = clock()
                claude_store().save(closed)
                await claude.sync_owed(claude.store, clock())
                clock.t += 2 * 3600.0
                await claude.store.refresh()
                await claude.sync_owed(claude.store, clock())
                published = claude.store.read("agent/claudebot/owed")["rows"]
                local = [r for r in claude_store().load(include_gone=True)
                         if r.item == "#12"]
                return published, [(r.state, r.closed_by) for r in local]
            published, local = asyncio.run(go())
        self.assertEqual(published, [])
        self.assertEqual(local, [("closed", "auto: org/app#12 closed")])

    def test_a_row_closed_on_github_reopens_after_the_short_retention_prune(self):
        channel, store = channel_with([progress("#610", "Codex"),
                                       ow.Row(kind="handoff", item="#610",
                                              debtor="Codex", owes="an answer",
                                              created_at=NOW - 86400,
                                              updated_at=NOW - 86400)],
                                      {"#610": "closed"})
        run(channel.owed_settle_from_github(now=NOW))
        self.assertEqual(store.open_rows(now=NOW), [])
        store.prune_closed(now=NOW + 2 * 3600.0,
                           keep_seconds=StateLink.OWED_KEEP_CLOSED_SECONDS)
        channel.owed_item_reader.states["#610"] = "open"
        later = NOW + 2 * OWED_GITHUB_RECHECK_SECONDS
        run(channel.owed_settle_from_github(now=later))
        self.assertEqual(sorted(row.id for row in store.open_rows(now=later)),
                         sorted([progress("#610", "Codex").id,
                                 ow.Row(kind="handoff", item="#610", debtor="Codex",
                                        owes="an answer").id]))


class TestManualCloseReply(unittest.TestCase):
    def case(self, reply, rows):
        from tests.test_owed_coordinator_1017 import make_test_channel, admin_event, peer_event
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        channel, store, _ad = make_test_channel(tmp.name, reply=reply)
        store.save_all(rows)
        from tests.test_owed_coordinator_1017 import Registry, link
        channel.state_link.store = Registry(
            {K.topic(307): {"links": [link(513, "owner/app", "development")]}})
        return channel, store, admin_event, peer_event

    def progress(self, debtor="Reasonix", item="#513"):
        return ow.Row(kind="progress", item=item, debtor=debtor,
                      owes=f"progress on {item}", topic="tg-307", repo="owner/app",
                      created_at=NOW - 3600, updated_at=NOW - 3600)

    def test_the_handle_form_closes_the_row(self):
        channel, store, admin_event, peer_event = self.case(
            "OWED CLOSE: owner/app#513 @Reasonix — done", [self.progress()])
        run(channel.handle_event(peer_event("@HermesBot tidy #513")))
        self.assertEqual(store.open_rows(), [])

    def test_the_alias_form_without_the_handle_sign_closes_the_row(self):
        channel, store, admin_event, peer_event = self.case(
            "OWED CLOSE: owner/app#513 Reasonix — done", [self.progress()])
        run(channel.handle_event(peer_event("@HermesBot tidy #513")))
        self.assertEqual(store.open_rows(), [])

    def test_the_reversed_debtor_then_item_form_closes_the_row(self):
        channel, store, admin_event, peer_event = self.case(
            "OWED CLOSE: @Reasonix #513 — done", [self.progress()])
        run(channel.handle_event(peer_event("@HermesBot tidy #513")))
        self.assertEqual(store.open_rows(), [])

    def test_a_handle_resolving_to_the_row_alias_closes_the_row(self):
        channel, store, admin_event, peer_event = self.case(
            "OWED CLOSE: owner/app#513 @ReasonixBot — done", [self.progress()])
        channel.config.peers["Reasonix"] = "ReasonixBot"
        run(channel.handle_event(peer_event("@HermesBot tidy #513")))
        self.assertEqual(store.open_rows(), [])

    def test_the_question_form_closes_the_admin_row(self):
        from tests.test_owed_coordinator_1017 import question
        channel, store, admin_event, peer_event = self.case(
            "OWED CLOSE: question owed-rows-999 — admin answered", [
                question("owed-rows-999", "tg-307", created=NOW - 3600)])
        admin = admin_event("@HermesBot yes, go ahead", message_id=77, date=NOW + 60)
        channel._test_clock["t"] = NOW + 60
        run(channel.handle_event(admin))
        self.assertEqual(store.open_rows(), [])

    def test_no_match_says_so_and_lists_the_candidate_rows(self):
        candidates = [self.progress("Reasonix", "#513"),
                      self.progress("DeepSeek", "#602")]
        channel, store, admin_event, peer_event = self.case(
            "OWED CLOSE: owner/app#513 @Codex — done", candidates)
        run(channel.handle_event(peer_event("@HermesBot tidy #513")))
        posted = channel._test_sender.sent[-1]["text"]
        self.assertIn("no open row matched", posted)
        self.assertIn("Reasonix", posted)
        self.assertIn("#513", posted)
        self.assertEqual(len(store.open_rows()), 2)

    def test_no_match_for_a_question_says_so_and_lists_the_question_rows(self):
        from tests.test_owed_coordinator_1017 import question
        channel, store, admin_event, peer_event = self.case(
            "OWED CLOSE: question missing-name — answered",
            [question("owed-rows-999", "tg-307", created=NOW - 3600)])
        admin = admin_event("@HermesBot yes, go ahead", message_id=77, date=NOW + 60)
        channel._test_clock["t"] = NOW + 60
        run(channel.handle_event(admin))
        posted = channel._test_sender.sent[-1]["text"]
        self.assertIn("no open row matched", posted)
        self.assertIn("owed-rows-999", posted)
        self.assertEqual(len(store.open_rows()), 1)


if __name__ == "__main__":
    unittest.main()
