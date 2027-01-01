"""Acceptance tests for #1132 slice S1: approval scope is the topic root, every home
approval form is recorded, and outside accounts still need admin approval.

Driven through public transport paths (approval card, admin messages, ROUTE, LINK) so the
red step on the parent fails on assertions, never on an import or collection error.
"""

from __future__ import annotations

import asyncio
import tempfile
import time
import unittest

from swarmly.state import approvals as approvals_mod
from swarmly.state import keys as K
from swarmly.state.records import Link, Topic, now_iso
from tests.aio import run
from tests.test_approve_opens_topic_980 import _enable, _open_work, _post_card
from tests.test_issue_1014_admin_asked_work import (
    REPO as R,
    TOPIC as T,
    _admin,
    _create_issue_reply,
    drain,
    make_env,
)
from tests.test_issue_approval_cards_971 import make_env as card_env
from tests.test_telegram_channel import GROUP
from tests.test_topic_cards import callback, flatten
from tests.test_home_coordinator_983 import TokenScripted
from tests.test_typed_approval_route_1061 import TypedApprovalRouteCase

REPO = "org/app"


class TopicScopeTests(unittest.IsolatedAsyncioTestCase):
    async def test_card_tap_in_home_records_root_and_swarm_slice_inherits(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel, _watcher, client, _adapter, _group = await card_env(tmp)
            project = _enable(channel)
            await _post_card(channel, project, 600, "Root work")
            buttons = flatten(channel.bot.sent[-1]["reply_markup"])
            cb, _ = callback(buttons[0][1])
            await channel._on_aiogram_callback(cb)
            await asyncio.sleep(0)
            store = channel.state_link.store
            self.assertTrue(approvals_mod.is_approved(store, REPO, 600))
            work = _open_work(channel, 600)
            self.assertEqual(len(work), 1, "the approved root did not open a topic")
            tid = work[0][0]
            topic = store.read(K.topic(tid)) or {}
            self.assertIn(f"{REPO.lower()}#600", topic.get("approved_roots") or [],
                          f"the topic did not record its approved root: {topic}")

            # A swarm-authored slice referencing the root with ordinary wording is in scope.
            client.item_meta = lambda repo, number: {
                (REPO.lower(), 601): {
                    "author": "test-bot", "is_pr": False,
                    "body": "Slice 1 of #599, tracked in #600",
                    "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    "state": "open"},
                (REPO.lower(), 602): {
                    "author": "stranger", "is_pr": False,
                    "body": "Part of #600",
                    "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    "state": "open"},
            }.get((str(repo).lower(), int(number)))
            channel._gh_client = client
            channel._run_own_task = lambda *a, **k: None
            channel.captured.clear()
            channel.state_link.note_reply(
                GROUP, tid, "LINK: #601 as work\nLINK: #602 as work")
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            tasks = list(getattr(channel.state_link, "_tasks", ()))
            if tasks:
                await asyncio.gather(*tasks)
            await asyncio.sleep(0)
            data = store.read(K.topic(tid)) or {}
            refs = [str(link.get("ref") or "") for link in data.get("links") or []]
            self.assertTrue(approvals_mod.is_approved(store, REPO, 601),
                            "the in-scope swarm slice was not approved")
            self.assertFalse(any(ref.endswith("/issues/602") for ref in refs),
                             "an outside account's item was linked without approval")
            self.assertFalse(approvals_mod.is_approved(store, REPO, 602),
                             "an outside account's item was approved by reference")

    async def test_any_wording_referencing_a_topic_item_is_in_scope_for_swarm_items(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel, client, _group, sent = await make_env(tmp)
            store = channel.state_link.store
            stamp = now_iso()
            topic = Topic(
                topic_id=T, chat_id=GROUP, title="round", status="open",
                opened_by="admin", opened_at=stamp, last_activity=stamp,
                links=[Link(
                    id="L1", provider="github", kind="issue",
                    ref=f"https://github.com/{R}/issues/600", role="work",
                    title="#600", status="open", phase="development", phase_at=stamp,
                    added_by="admin:1", added_at=stamp,
                    updated_by="admin:1", updated_at=stamp)])
            await store.write(K.topic(T), topic.to_dict())
            await store.refresh()
            await approvals_mod.record_approval(store, R, 600, by="admin:1",
                                                source="card")
            bodies = {
                601: "Slice 1 of #599, tracked in #600",
                602: "Related to #600 (plain mention)",
                603: "Fixes #600",
            }
            for number, body in bodies.items():
                client.add(R, number, author="test-bot", body=body)
            client.add(R, 610, author="test-bot", body="tracked in #600", is_pr=True)
            channel.state_link.note_reply(
                GROUP, T,
                "LINK: #601 as work\nLINK: #602 as work\nLINK: #603 as work\n"
                "LINK: #610 as work")
            await drain(channel)
            refs = [lk.get("ref") for lk in
                    (store.read(K.topic(T)) or {}).get("links") or []]
            for number in list(bodies) + [610]:
                self.assertTrue(any(str(ref or "").endswith(f"/{number}")
                                    for ref in refs),
                                f"#{number} was refused: {refs}\n{sent}")
                self.assertTrue(approvals_mod.is_approved(store, R, number), number)
            roots = (store.read(K.topic(T)) or {}).get("approved_roots") or []
            self.assertFalse(any(root.endswith("#601") or root.endswith("#602")
                                 or root.endswith("#610") for root in roots),
                             f"an inherited child became a root: {roots}")

    async def test_outside_account_referencing_topic_item_still_needs_approval(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel, client, _group, sent = await make_env(tmp)
            store = channel.state_link.store
            stamp = now_iso()
            topic = Topic(
                topic_id=T, chat_id=GROUP, title="round", status="open",
                opened_by="admin", opened_at=stamp, last_activity=stamp,
                links=[Link(
                    id="L1", provider="github", kind="issue",
                    ref=f"https://github.com/{R}/issues/600", role="work",
                    title="#600", status="open", phase="development", phase_at=stamp,
                    added_by="admin:1", added_at=stamp,
                    updated_by="admin:1", updated_at=stamp)])
            await store.write(K.topic(T), topic.to_dict())
            await store.refresh()
            await approvals_mod.record_approval(store, R, 600, by="admin:1",
                                                source="card")
            client.add(R, 604, author="stranger", body="tracked in #600")
            channel.state_link.note_reply(GROUP, T, "LINK: #604 as work")
            await drain(channel)
            refs = [lk.get("ref") for lk in
                    (store.read(K.topic(T)) or {}).get("links") or []]
            self.assertFalse(any(str(ref or "").endswith("/issues/604")
                                 for ref in refs), refs)
            self.assertFalse(approvals_mod.is_approved(store, R, 604))
            self.assertTrue(any("not approved" in str(text).lower()
                                for text, _kw in sent), sent)


    async def test_swarm_item_filed_from_the_approved_topic_is_in_scope(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel, client, _group, sent = await make_env(tmp)
            store = channel.state_link.store
            stamp = now_iso()
            topic = Topic(
                topic_id=T, chat_id=GROUP, title="round", status="open",
                opened_by="admin", opened_at=stamp, last_activity=stamp,
                approved_roots=[f"{R.lower()}#600"],
                links=[Link(
                    id="L1", provider="github", kind="issue",
                    ref=f"https://github.com/{R}/issues/600", role="work",
                    title="#600", status="open", phase="development", phase_at=stamp,
                    added_by="admin:1", added_at=stamp,
                    updated_by="admin:1", updated_at=stamp)])
            await store.write(K.topic(T), topic.to_dict())
            await store.refresh()
            await approvals_mod.record_approval(store, R, 600, by="admin:1",
                                                source="card")
            await store.write(K.filed(R, 615), {
                "repo": R, "number": 615, "ref": "#615",
                "topic_chat": GROUP, "topic_thread": T, "title": "round",
                "by": "Claudebot", "issue_author": "test-bot", "at": stamp})
            client.add(R, 615, author="test-bot", body="Filed in this topic only")
            channel.state_link.note_reply(GROUP, T, "LINK: #615 as work")
            await drain(channel)
            self.assertTrue(approvals_mod.is_approved(store, R, 615),
                            f"filed-from-topic item was not in scope: {sent}")
            refs = [lk.get("ref") for lk in
                    (store.read(K.topic(T)) or {}).get("links") or []]
            self.assertTrue(any(str(ref or "").endswith("/issues/615")
                                for ref in refs), refs)

    async def test_coordinator_link_of_an_admin_approved_root_records_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel, _client, _group, _sent = await make_env(tmp)
            store = channel.state_link.store
            await approvals_mod.record_approval(store, R, 630, by="admin:1",
                                                source="admin-message")
            channel.state_link.note_reply(GROUP, T, "LINK: #630 as work")
            await drain(channel)
            topic = store.read(K.topic(T)) or {}
            self.assertIn(f"{R.lower()}#630", topic.get("approved_roots") or [],
                          f"the topic did not record its approved root: {topic}")

    async def test_admin_link_command_records_the_topic_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel, _client, _group, _sent = await make_env(tmp)
            store = channel.state_link.store
            await channel.handle_event(_admin("/link #620 as work", mid=90,
                                              thread_id=T))
            await drain(channel)
            self.assertTrue(approvals_mod.is_approved(store, R, 620))
            topic = store.read(K.topic(T)) or {}
            self.assertIn(f"{R.lower()}#620", topic.get("approved_roots") or [],
                          f"admin /link did not record the topic root: {topic}")


class WatcherTopicScopeTests(unittest.IsolatedAsyncioTestCase):
    async def test_watcher_approves_new_swarm_issue_and_pr_mentioning_topic_item(self):
        from pathlib import Path
        from swarmly.github.watch import GitHubWatcher
        from swarmly.telegram.adapters.base import AdapterReply
        with tempfile.TemporaryDirectory() as tmp:
            channel, client, _group, _sent = await make_env(tmp)
            store = channel.state_link.store
            stamp = now_iso()
            topic = Topic(
                topic_id=T, chat_id=GROUP, title="round", status="open",
                opened_by="admin", opened_at=stamp, last_activity=stamp,
                approved_roots=[f"{R.lower()}#600"],
                links=[Link(
                    id="L1", provider="github", kind="issue",
                    ref=f"https://github.com/{R}/issues/600", role="work",
                    title="#600", status="open", phase="development", phase_at=stamp,
                    added_by="admin:1", added_at=stamp,
                    updated_by="admin:1", updated_at=stamp)])
            await store.write(K.topic(T), topic.to_dict())
            await store.refresh()
            await approvals_mod.record_approval(store, R, 600, by="admin:1",
                                                source="card")
            watcher = GitHubWatcher(
                channel.config, client=client,
                state_path=Path(tmp) / "poll.json", channel=channel)
            watcher._may_poll = lambda: True

            async def delivered(*_a, **_k):
                return AdapterReply(text="ok", ok=True)

            watcher._deliver = delivered
            await watcher.poll_once()                 # baseline: empty
            client.issues = [{
                "number": 611, "title": "Swarm slice",
                "body": "tracked in #600",
                "author": {"login": "test-bot"},
                "url": f"https://github.com/{R}/issues/611"}]
            await watcher.poll_once()
            self.assertTrue(approvals_mod.is_approved(store, R, 611),
                            "a swarm issue referencing the topic root was not in scope")
            client.prs = [{
                "number": 612, "title": "Swarm PR",
                "body": "tracked in #600",
                "author": {"login": "test-bot"},
                "headRefName": "deepseek/612", "headRefOid": "aaa1111",
                "url": f"https://github.com/{R}/pull/612"}]
            await watcher.poll_once()
            self.assertTrue(approvals_mod.is_approved(store, R, 612),
                            "a swarm PR referencing the topic root was not in scope")


class HomeApprovalFormsTests(TypedApprovalRouteCase):
    def test_every_home_approval_form_is_recorded_and_negations_stay_unapproved(self):
        home = self.make_channel("Hermes", adapter=TokenScripted())
        self.start(home)

        async def go():
            store = await self.ready(home)
            forms = [
                ("/approve #201", 201),
                ("approve #202", 202),
                ("Approved #203", 203),
                ("#204 approved", 204),
                ("I approve #205", 205),
                ("Go ahead with #206", 206),
                ("Start #207", 207),
                ("Please finish #208", 208),
                ("Please continue with #209", 209),
                ("Please complete #210", 210),
                ("Go ahead #211", 211),
            ]
            for mid, (text, number) in enumerate(forms, start=10):
                await home.handle_event(self.admin(text, message_id=mid))
                await self.drain(home)
                self.assertTrue(
                    approvals_mod.is_approved(store, REPO, number),
                    f"{text!r} was not recorded as an approval of #{number}")
            for mid, (text, number) in enumerate([
                    ("Reasonix approved #221", 221),
                    ("Is #222 approved?", 222),
                    ("#223 is not approved", 223),
                    ("approved #224 yesterday but hold it", 224),
            ], start=50):
                await home.handle_event(self.admin(text, message_id=mid))
                await self.drain(home)
                self.assertFalse(
                    approvals_mod.is_approved(store, REPO, number),
                    f"{text!r} must approve nothing")

        run(go())

    def test_typed_home_approval_route_records_topic_root(self):
        adapter = TokenScripted()
        home = self.make_channel("Hermes", adapter=adapter)
        self.start(home)

        async def go():
            store = await self.ready(home)
            await home.handle_event(self.admin("/approve #230", message_id=30))
            await self.drain(home)
            self.assertTrue(approvals_mod.is_approved(store, REPO, 230))
            self.assertIsInstance(store.read(K.route(REPO, 230)), dict,
                                  "typed /approve did not create a route request")
            await self.beat_route(
                home, adapter, f"ROUTE: #230 new — Root topic | approved",
                now=self.clock() + 61)
            tids = self.links(home, number=230)
            self.assertEqual(len(tids), 1, tids)
            topic = store.read(K.topic(tids[0])) or {}
            self.assertIn(f"{REPO.lower()}#230", topic.get("approved_roots") or [],
                          f"the routed topic did not record its root: {topic}")

        run(go())


class WorkRequestVerbTests(unittest.IsolatedAsyncioTestCase):
    def test_finish_complete_continue_are_work_requests_but_status_lines_are_not(self):
        for text in (
            "Finish up the development for 560",
            "Please finish #560",
            "Please continue with #560",
            "Please complete the development for 560",
        ):
            self.assertTrue(approvals_mod.is_work_request(text), text)
        for text in (
            "Finished #560",
            "Complete",
            "Development complete",
            "Finish pending",
            "Please don't finish #560",
            "Did you finish #560?",
        ):
            self.assertFalse(approvals_mod.is_work_request(text), text)

    async def test_each_work_request_verb_approves_issues_filed_in_the_turn(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel, client, _group, _sent = await make_env(tmp)
            forms = [
                ("Go ahead with the export worker", 701),
                ("Start the export worker", 702),
                ("Finish up the development for the export worker", 703),
                ("Please continue with the export worker", 704),
                ("Please complete the export worker", 705),
            ]
            for index, (text, number) in enumerate(forms, start=1):
                from tests.test_issue_1014_admin_asked_work import TurnAdapter
                adapter = TurnAdapter(
                    f"LINK: #{number} as work",
                    on_respond=_create_issue_reply(client, numbers=[number]))
                channel._adapter_for = lambda chat, thread, a=adapter: a
                await channel.handle_event(
                    _admin(text, mid=100 + index, thread_id=T))
                await drain(channel)
                self.assertTrue(
                    approvals_mod.is_approved(channel.state_link.store, R, number),
                    f"{text!r} did not approve #{number} filed in its turn")
                refs = [lk.get("ref") for lk in
                        (channel.state_link.store.read(K.topic(T)) or {})
                        .get("links") or []]
                self.assertTrue(any(str(ref or "").endswith(f"/issues/{number}")
                                    for ref in refs),
                                f"{text!r}: #{number} was not linked: {refs}")


if __name__ == "__main__":
    unittest.main()
