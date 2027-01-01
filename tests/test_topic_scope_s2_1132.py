"""Acceptance tests for #1132 slice S2: no refusals for in-scope LINK/ASSIGN/PHASE,
automatic PR placement, reviewer retention across link-kind switches, no admin rows, and
one refusal line/wake.

Driven through coordinator replies, watcher polls and build starts so the parent run fails
on assertions, never imports.
"""

from __future__ import annotations

import asyncio
import tempfile
import time
import unittest
from pathlib import Path

from swarmly.state import approvals as approvals_mod
from swarmly.state import keys as K
from swarmly.state.records import Link, Topic, now_iso
from swarmly.telegram.config import GitHubSettings
from tests.aio import run
from tests.test_issue_1014_admin_asked_work import REPO as R, TOPIC as T, make_env
from tests.test_joint_plans_1069 import (
    GROUP,
    HOME,
    REPO,
    TOPIC,
    PlanCase,
)
from tests.test_pr_placement_route_1095 import (
    ISSUE,
    ISSUE_URL,
    PR,
    PR_URL,
    PrPlacementCase,
    issue_link,
)

SLICE = 1301
SLICE2 = 1302
PR2 = 1310
TRACK = 1320
REF = 1321
OUTSIDE = 1330


class ScopeMeta:
    """GitHub metadata for a set of items in one repository."""

    def __init__(self, items):
        self.items = {int(k): dict(v) for k, v in items.items()}

    def item_meta(self, repo, number):
        found = self.items.get(int(number))
        return dict(found) if found is not None else None


def _item(number, *, body="", author="efty-swarm-bot", is_pr=False, state="open"):
    return {"author": author, "body": body, "is_pr": bool(is_pr), "state": state,
            "created_at": "2026-12-30T00:00:00Z"}


class ScopeS2Case(PrPlacementCase):
    def channels_for(self):
        for alias in ("Hermes", "Codex", "Reasonix", "Antigravity"):
            self.make_channel(alias)

    async def seed_scope(self, *, meta_items, extra_links=(), approved=None):
        links = [issue_link()] + list(extra_links)
        store = await self.seed(
            approvals=[(REPO, ISSUE)], links={TOPIC: links},
            home_coordination=True, lease_alias="Hermes")
        rec = dict(store.read(K.topic(TOPIC)) or {})
        rec["approved_roots"] = [f"{REPO.lower()}#{ISSUE}"]
        applied = await store.write(K.topic(TOPIC), rec)
        assert getattr(applied, "applied", True), applied
        await store.release_lease()
        codex_store = self.channels["Codex"].state_link.store
        await codex_store.refresh()
        await codex_store.claim_lease(10 ** 6)
        for ch in self.channels.values():
            await ch.state_link.store.refresh()
        self._swarm_all(ScopeMeta(meta_items))
        return codex_store

    def _swarm_all(self, client):
        for ch in self.channels.values():
            ch.config.github = GitHubSettings(login="efty-swarm-bot")
            ch._gh_client = client

    def _links(self, store, tid=TOPIC):
        data = store.read(K.topic(tid)) or {}
        return {str(lk.get("id")): lk for lk in data.get("links") or ()}


class NoRefusalsForInScopeTests(ScopeS2Case):
    def test_in_scope_slices_link_assign_phase_and_start_without_admin_rows(self):
        self.channels_for()

        async def go():
            store = await self.seed_scope(meta_items={
                SLICE: _item(SLICE, body="Slice 1, tracked in #1095"),
                SLICE2: _item(SLICE2, body=""),
            })
            await self.send_lines(
                "Codex",
                f"LINK: #{SLICE} as work\nLINK: #{SLICE2} as work\n"
                f"ASSIGN: @Antigravity #{SLICE} as developer\n"
                f"ASSIGN: @Antigravity #{SLICE2} as developer\n"
                f"PHASE: #{SLICE} review\nPHASE: #{SLICE2} review\n"
                f"WAIT admin approval of #{SLICE} from admin\n"
                f"WAIT merge #{SLICE} head abc1234 from admin",
                thread_id=TOPIC, message_id=10)
            posted = "\n".join(self.sent_texts("Codex"))
            self.assertNotIn("Registry refused", posted)
            self.assertNotIn("not placed", posted.lower())
            self.assertNotIn("not approved", posted.lower())
            by_num = {str(lk.get("ref") or "").rsplit("/", 1)[-1]: lk
                      for lk in self._links(store).values()}
            for number in (SLICE, SLICE2):
                link = by_num.get(str(number))
                self.assertIsInstance(
                    link, dict, f"#{number} was not linked: {posted}\n{by_num}")
                self.assertEqual(link.get("phase"), "review")
                self.assertEqual([a.get("agent") for a in link.get("assignees") or []],
                                 ["Antigravity"], link)
                self.assertTrue(approvals_mod.is_approved(store, REPO, number), number)
                self.assertIsNone(store.read(K.waiting(REPO, number)), number)
                self.assertIsNone(store.read(K.route(REPO, number)), number)
            self.assertIn("WAIT merge from admin not recorded", posted)
            rows = [row for row in self.channels["Codex"].owed_store().load()
                    if row.is_open and str(row.debtor or "").lower() == "admin"]
            self.assertEqual(rows, [], f"admin owed rows opened for in-scope slices: {rows}")
            self.assertTrue(await self.dev_start(SLICE, thread_id=TOPIC),
                            self.sent_texts("Antigravity"))
            self.assertTrue(await self.dev_start(SLICE2, thread_id=TOPIC),
                            self.sent_texts("Antigravity"))
            self.assertFalse(any("not placed" in text
                                 for text in self.sent_texts("Antigravity")),
                             self.sent_texts("Antigravity"))

        run(go())

    def test_in_scope_pr_link_and_phase_accepted_placed_and_handoff_not_held(self):
        self.channels_for()

        async def go():
            store = await self.seed_scope(meta_items={
                PR2: _item(PR2, body=f"Closes #{ISSUE}", is_pr=True),
            })
            pr_url = f"https://github.com/{REPO}/pull/{PR2}"
            await self.send_lines(
                "Codex",
                f"LINK: {pr_url} as work\n"
                f"PHASE: {pr_url} review\n"
                f"@AntigravityBot: build PR #{PR2}",
                thread_id=TOPIC, message_id=20)
            posted = "\n".join(self.sent_texts("Codex"))
            self.assertNotIn("Registry refused", posted)
            self.assertNotIn("not placed", posted.lower())
            self.assertNotIn("Held hand-off", posted)
            self.assertEqual([key for key in store.keys("held-handoff/")], [],
                             "an in-scope hand-off was held")
            refs = [lk for lk in self._links(store).values()
                    if str(lk.get("ref") or "").endswith(f"/pull/{PR2}")]
            self.assertEqual(len(refs), 1, f"the PR was not linked: {posted}")
            self.assertEqual(refs[0].get("phase"), "review")
            self.assertIsNone(store.read(K.waiting(REPO, PR2)))
            self.assertIsNone(store.read(K.route(REPO, PR2)))
            self.assertTrue(await self.dev_start(PR2, thread_id=TOPIC),
                            self.sent_texts("Antigravity"))

        run(go())


class ReviewerAcrossLinkKindTests(ScopeS2Case):
    def test_reviewer_on_tracking_and_reference_survives_kind_switch(self):
        self.channels_for()

        async def go():
            stamp = now_iso()
            tracking = Link(
                id="L2", provider="github", kind="issue",
                ref=f"https://github.com/{REPO}/issues/{TRACK}", role="tracking",
                title=f"#{TRACK} Design", added_by="admin:1", added_at=stamp,
                updated_by="admin:1", updated_at=stamp)
            reference = Link(
                id="L3", provider="github", kind="pr",
                ref=f"https://github.com/{REPO}/pull/{REF}", role="reference",
                title=f"PR #{REF}", added_by="admin:1", added_at=stamp,
                updated_by="admin:1", updated_at=stamp)
            store = await self.seed_scope(
                meta_items={TRACK: _item(TRACK, body=f"Part of #{ISSUE}", is_pr=False),
                            REF: _item(REF, body=f"Related to #{ISSUE}", is_pr=True)},
                extra_links=(tracking, reference))
            await self.send_lines(
                "Codex",
                "ASSIGN: @Antigravity L2 as reviewer\n"
                "ASSIGN: @Antigravity L3 as reviewer",
                thread_id=TOPIC, message_id=30)
            posted = "\n".join(self.sent_texts("Codex"))
            self.assertNotIn("Registry refused", posted)
            by_id = self._links(store)
            self.assertIn(("Antigravity", "reviewer"),
                          [(a.get("agent"), a.get("as"))
                           for a in by_id["L2"].get("reviewers") or []])
            self.assertIn(("Antigravity", "reviewer"),
                          [(a.get("agent"), a.get("as"))
                           for a in by_id["L3"].get("reviewers") or []])
            for target, role_line, expect_role in (
                    ("L2", f"LINK: #{TRACK} as reference", "reference"),
                    ("L2", f"LINK: #{TRACK} as tracking", "tracking"),
                    ("L3", f"LINK: https://github.com/{REPO}/pull/{REF} as tracking",
                     "tracking"),
                    ("L3", f"LINK: https://github.com/{REPO}/pull/{REF} as reference",
                     "reference")):
                await self.send_lines("Codex", role_line, thread_id=TOPIC,
                                      message_id=40)
                link = self._links(store)[target]
                self.assertEqual(link.get("role"), expect_role,
                                 f"{role_line}: {link}")
                self.assertIn(
                    ("Antigravity", "reviewer"),
                    [(a.get("agent"), a.get("as"))
                     for a in link.get("reviewers") or []],
                    f"{role_line} dropped the reviewer: {link}")
                self.assertEqual(link.get("assignees") or [], [],
                                 f"{role_line} put reviewers in assignees: {link}")

        run(go())


class WatcherPrAutoLinkTests(unittest.IsolatedAsyncioTestCase):
    async def test_swarm_pr_closing_in_scope_issue_links_itself_with_no_turn_or_card(self):
        from swarmly.github.watch import GitHubWatcher
        from swarmly.telegram.adapters.base import AdapterReply
        from tests.test_issue_1014_admin_asked_work import drain
        with tempfile.TemporaryDirectory() as tmp:
            channel, client, _group, sent = await make_env(tmp)
            store = channel.state_link.store
            stamp = now_iso()
            await store.write(K.topic(T), Topic(
                topic_id=T, chat_id=GROUP, title="round", status="open",
                opened_by="admin", opened_at=stamp, last_activity=stamp,
                approved_roots=[f"{R.lower()}#600"],
                links=[Link(
                    id="L1", provider="github", kind="issue",
                    ref=f"https://github.com/{R}/issues/600", role="work",
                    title="#600", status="open", phase="development", phase_at=stamp,
                    added_by="admin:1", added_at=stamp,
                    updated_by="admin:1", updated_at=stamp)]).to_dict())
            await store.refresh()
            await approvals_mod.record_approval(store, R, 600, by="admin:1",
                                                source="card")
            project = channel.effective_projects()["app"]
            project.home_coordination = True
            channel._gh_client = client
            watcher = GitHubWatcher(
                channel.config, client=client,
                state_path=Path(tmp) / "poll.json", channel=channel)
            watcher._may_poll = lambda: True

            async def delivered(*_a, **_k):
                return AdapterReply(text="ok", ok=True)

            watcher._deliver = delivered
            await watcher.poll_once()                 # baseline: empty
            client.prs = [{
                "number": 611, "title": "Swarm PR",
                "body": "Closes #600",
                "author": {"login": "test-bot"},
                "headRefName": "deepseek/611", "headRefOid": "aaa1111",
                "url": f"https://github.com/{R}/pull/611"}]
            outcome = await watcher.poll_once()
            await drain(channel)
            data = store.read(K.topic(T)) or {}
            refs = [lk for lk in data.get("links") or ()
                    if str(lk.get("ref") or "").endswith("/pull/611")]
            self.assertEqual(len(refs), 1,
                             f"the swarm PR did not link itself: {data}\n{sent}")
            self.assertEqual(refs[0].get("role"), "work")
            self.assertTrue(approvals_mod.is_approved(store, R, 611))
            self.assertIsNone(store.read(K.waiting(R, 611)))
            self.assertIsNone(store.read(K.route(R, 611)))
            self.assertEqual(channel.bot.sent, [], "an approval card was posted")
            admin_rows = [row for row in channel.owed_store().load()
                          if row.is_open and str(row.debtor or "").lower() == "admin"]
            self.assertEqual(admin_rows, [], f"admin owed rows opened: {admin_rows}")
            self.assertEqual(getattr(outcome, "turns_queued", 0), 0)
            self.assertEqual(getattr(outcome, "monitor_wakes", 0), 0)
            self.assertFalse(any("not approved" in str(text).lower()
                                 or "Registry refused" in str(text)
                                 for text, _kw in sent), sent)
            # A new in-scope swarm issue likewise needs no approval card, turn or admin row.
            client.issues = [{
                "number": 612, "title": "Swarm slice",
                "body": "tracked in #600",
                "author": {"login": "test-bot"},
                "url": f"https://github.com/{R}/issues/612"}]
            outcome2 = await watcher.poll_once()
            await drain(channel)
            self.assertTrue(approvals_mod.is_approved(store, R, 612))
            self.assertEqual(channel.bot.sent, [], "an approval card was posted for #612")
            self.assertEqual(getattr(outcome2, "turns_queued", 0), 0)
            self.assertEqual(getattr(outcome2, "monitor_wakes", 0), 0)
            self.assertEqual(channel._own_briefs, [], channel._own_briefs)


class RefusalNoiseTests(ScopeS2Case):
    def test_one_line_per_cause_and_the_coordinator_is_woken_at_most_once(self):
        self.channels_for()

        async def go():
            store = await self.seed_scope(meta_items={
                OUTSIDE: _item(OUTSIDE, body=f"Part of #{ISSUE}", author="stranger"),
            })
            coord = self.channels["Codex"]
            briefs = []
            coord._run_own_task = (
                lambda text, chat, thread, name="": briefs.append(text))
            reply = (f"LINK: #{OUTSIDE} as work\n"
                     f"ASSIGN: @Antigravity #{OUTSIDE} as developer\n"
                     f"PHASE: #{OUTSIDE} review\n"
                     f"@AntigravityBot: build #{OUTSIDE}")
            for mid in (50, 51):
                self.adapters["Codex"].replies = [reply]
                await coord.handle_event(self.admin(
                    "coordinator, update", thread_id=TOPIC, message_id=mid))
                await self.drain(coord)
            notices = [row["text"] for row in coord._test_sender.sent
                       if "Registry refused" in row["text"]
                       or "Held hand-off" in row["text"]]
            self.assertTrue(notices, coord._test_sender.sent)
            lines = [ln for text in notices for ln in text.splitlines() if ln.strip()]
            self.assertEqual(len(lines), 1,
                             f"one cause produced several lines/repeats: {notices}")
            self.assertIn("not approved", lines[0].lower())
            self.assertEqual(len(briefs), 1,
                             f"the refusal woke the coordinator more than once: {briefs}")
            self.assertFalse(approvals_mod.is_approved(store, REPO, OUTSIDE))

        run(go())


if __name__ == "__main__":
    unittest.main()
