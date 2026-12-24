"""Acceptance tests for #971 (#967 slice 2): Approve/Dismiss cards and no-turn GitHub flow."""

from __future__ import annotations

import asyncio
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

from swarmly.github.watch import GitHubWatcher
from swarmly.state import approvals as approvals_mod
from swarmly.state import keys as K
from swarmly.state.records import Link, Topic, now_iso
from swarmly.state.store import MemoryLog, MemoryStore
from swarmly.telegram.adapters.base import AdapterReply
from swarmly.telegram.config import GitHubSettings, ProjectSettings
from swarmly.telegram.projects import ProjectRouter
from tests.aio import run
from tests.test_state_store import Clock as StoreClock, FakeGroup
from tests.test_swarm_projects import _make_store_channel
from tests.test_telegram_channel import ADMIN_ID, GROUP, event
from tests.test_topic_cards import CardBot, callback, flatten

TOPIC = 42
REPO = "org/app"


class Recording:
    def __init__(self):
        self.prompts = []

    def transcript_roots(self):
        return []

    async def respond(self, message):
        self.prompts.append(message.text or "")
        return AdapterReply(text="noted", ok=True)


class Client:
    def __init__(self):
        self.issues = []
        self.prs = []
        self.comments = []
        self.notifs = []

    def open_issues(self, repo, limit=100):
        return list(self.issues)

    def open_prs(self, repo, limit=30):
        return list(self.prs)

    def open_pr_checks(self, repo, limit=30):
        return []

    def notifications(self, repo=None):
        return list(self.notifs)

    def issues_with_label(self, repo, label, state="all"):
        return []

    def issue_comments(self, repo, since=None):
        return list(self.comments)

    def issue_view(self, repo, number):
        return None

    def pr_view(self, repo, number):
        return None

    def mark_notification_read(self, notif_id):
        return True


def _iso(epoch: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch))


async def make_env(tmp: str, *, home_topic=TOPIC, members=None):
    clock = StoreClock()
    group = FakeGroup(clock)
    channel = _make_store_channel(
        tmp_dir=Path(tmp), alias="Claudebot", bot_name="Claude_obot",
        role="coordinator", group=group,
        projects={"app": {"repo": REPO, "topics": [TOPIC],
                          "members": members or {"Claudebot": {"roles": ["coordinator"]}}}},
        workspace={"root": tmp}, fake_add_clone=False,
    )
    await channel.state_link.store.start()
    await channel.state_link.store.claim_lease(10 ** 6)
    channel.bot = CardBot()
    captured = []
    _orig_send = channel.send

    async def _capture(text, **kw):
        captured.append((str(text), kw))
        return await _orig_send(text, **kw)

    channel.send = _capture
    channel.captured = captured
    channel.is_coordinator = lambda **_kw: True
    channel.project_auto_pause_reason = lambda key, now=None: ""
    adapter = Recording()
    channel._adapter_for = lambda chat, thread: adapter
    channel.adapter = adapter
    project = ProjectSettings(
        key="app", repo=REPO, cwd=tmp, topics=[(None, TOPIC)],
        members=members or {"Claudebot": {"roles": ["coordinator"]}},
    )
    project.home_topic = home_topic
    channel.effective_projects = lambda: {"app": project}
    channel.config.projects = {"app": project}
    channel.config.github = GitHubSettings(login="test-bot", poll_minutes=5,
                                           backlog_hours=24)
    channel.router = ProjectRouter([project], GROUP)
    channel.topics.remember(GROUP, TOPIC, "round")
    client = Client()
    watcher = GitHubWatcher(channel.config, client=client,
                            state_path=Path(tmp) / "poll.json", channel=channel)
    watcher._may_poll = lambda: True
    return channel, watcher, client, adapter, group


def _issue(number, title="New thing"):
    return {"number": number, "title": title, "body": "",
            "author": {"login": "someone"},
            "url": f"https://github.com/{REPO}/issues/{number}"}


async def _seed_link(channel, number, role="work"):
    stamp = now_iso()
    topic = Topic(
        topic_id=TOPIC, chat_id=GROUP, title="round", status="open",
        opened_by="admin", opened_at=stamp, last_activity=stamp,
        links=[Link(
            id="L1", provider="github", kind="issue",
            ref=f"https://github.com/{REPO}/issues/{number}", role=role,
            title=f"#{number}", status="open", phase="development",
            phase_at=stamp, added_by="admin", added_at=stamp,
            updated_by="admin", updated_at=stamp,
        )],
    )
    await channel.state_link.store.write(K.topic(TOPIC), topic.to_dict())
    await channel.state_link.store.refresh()


class ApprovalCardTests(unittest.IsolatedAsyncioTestCase):
    async def test_three_new_issues_in_one_poll_give_one_card_zero_turns_links_assignments(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel, watcher, client, adapter, _group = await make_env(tmp)
            await watcher.poll_once()                         # baseline: empty
            client.issues = [
                _issue(483, "First new issue"),
                _issue(484, "Second new issue"),
                _issue(485, "Third new issue"),
            ]
            outcome = await watcher.poll_once()

            self.assertEqual(len(channel.bot.sent), 1, channel.bot.sent)
            card = channel.bot.sent[-1]
            self.assertIn("#483", card["text"])
            self.assertIn("#484", card["text"])
            self.assertIn("#485", card["text"])
            buttons = flatten(card["reply_markup"])
            self.assertEqual([label for label, _ in buttons], ["Approve", "Dismiss"])
            self.assertEqual(adapter.prompts, [], "a new-item card started a model turn")
            self.assertEqual(outcome.turns_queued, 0)
            self.assertEqual(outcome.monitor_wakes, 0)
            data = channel.state_link.store.read(K.topic(TOPIC)) or {}
            self.assertEqual(data.get("links") or [], [])
            self.assertEqual(data.get("agents") or {}, {})
            for number in (483, 484, 485):
                self.assertFalse(approvals_mod.is_approved(
                    channel.state_link.store, REPO, number))

    async def test_approve_wakes_once_for_approved_only_dismiss_wakes_nobody_admin_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel, watcher, client, adapter, _group = await make_env(tmp)
            await watcher.poll_once()
            client.issues = [_issue(483, "First")]
            await watcher.poll_once()
            buttons = flatten(channel.bot.sent[-1]["reply_markup"])
            approve = buttons[0][1]
            # non-admin tap: refused, no approval, no wake
            refused, answered = callback(approve, user=99)
            await channel._on_aiogram_callback(refused)
            self.assertTrue(answered and "admin" in answered[0].lower(), answered)
            self.assertEqual(adapter.prompts, [])
            self.assertFalse(approvals_mod.is_approved(
                channel.state_link.store, REPO, 483))
            # admin approve: approves only its item and wakes once
            ok, answered = callback(approve)
            await channel._on_aiogram_callback(ok)
            await asyncio.sleep(0)
            self.assertTrue(approvals_mod.is_approved(
                channel.state_link.store, REPO, 483))
            self.assertEqual(len(adapter.prompts), 1)
            self.assertIn("#483", adapter.prompts[0])
            # second tap is a no-op: no second wake
            again, answered2 = callback(approve)
            await channel._on_aiogram_callback(again)
            await asyncio.sleep(0)
            self.assertEqual(len(adapter.prompts), 1)
            self.assertTrue(answered2)
            # a later card dismissed wakes nobody and approves nothing
            client.issues.append(_issue(484, "Second"))
            await watcher.poll_once()
            dismiss_buttons = flatten(channel.bot.sent[-1]["reply_markup"])
            dismiss = dismiss_buttons[1][1]
            d, _ = callback(dismiss)
            await channel._on_aiogram_callback(d)
            await asyncio.sleep(0)
            self.assertEqual(len(adapter.prompts), 1)
            self.assertFalse(approvals_mod.is_approved(
                channel.state_link.store, REPO, 484))
            denied = channel.state_link.store.read(K.approval(REPO, 484))
            self.assertEqual(denied.get("approved"), False, denied)
            self.assertNotIn("#484", adapter.prompts[0],
                             "the wake included a dismissed item")
            # a third item's approval wakes once for that card's approved items only
            client.issues.append(_issue(485, "Third"))
            await watcher.poll_once()
            approve_buttons = flatten(channel.bot.sent[-1]["reply_markup"])
            third, _ = callback(approve_buttons[0][1])
            await channel._on_aiogram_callback(third)
            await asyncio.sleep(0)
            self.assertEqual(len(adapter.prompts), 2)
            self.assertIn("#485", adapter.prompts[1])
            self.assertNotIn("#483", adapter.prompts[1])
            self.assertNotIn("#484", adapter.prompts[1])
            self.assertTrue(approvals_mod.is_approved(
                channel.state_link.store, REPO, 485))
            # pre-existing cards survive a reload/restart with their decision
            restarted = channel._load_topic_cards()
            rc = [c for c in restarted.values() if c.kind == "approval"]
            self.assertEqual(len(rc), 3)
            self.assertTrue(all(not c.is_open for c in rc))

    async def test_a_dismissed_item_does_not_later_inherit_approval(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel, _watcher, _client, _adapter, _group = await make_env(tmp)
            store = channel.state_link.store
            await channel.state_link.approve_item(REPO, 1, by="admin:1")
            await channel.state_link.deny_item(REPO, 2, by="admin:1")
            from swarmly.state import approvals as approvals_mod
            self.assertFalse(await approvals_mod.record_approval(
                store, REPO, 2, by="github:test-bot", source="inherited",
                inherited_from=f"{REPO}#1"))
            self.assertFalse(approvals_mod.is_approved(store, REPO, 2))

    async def test_approve_still_acts_on_a_channel_without_a_state_store(self):
        from tests.test_telegram_channel import make_channel, make_config
        with tempfile.TemporaryDirectory() as tmp:
            project = ProjectSettings(
                key="app", repo=REPO, cwd=tmp, topics=[(None, TOPIC)],
                members={"Claudebot": {"roles": ["coordinator"]}},
            )
            project.home_topic = TOPIC
            channel = make_channel(make_config(
                agent={"alias": "Claudebot", "name": "Claude_obot",
                       "admin_user_id": ADMIN_ID},
                adapter={"type": "echo", "cwd": tmp}))
            channel.bot = CardBot()
            channel.is_coordinator = lambda **_kw: True
            channel.effective_projects = lambda: {"app": project}
            channel.router = ProjectRouter([project], GROUP)
            adapter = Recording()
            channel._adapter_for = lambda chat, thread: adapter
            await channel.post_monitoring_card(
                project=project, kind="approval", items=["#13 New thing (issue)"],
                text="1 new item waits for approval.", repo=REPO, chat_id=GROUP,
                thread_id=TOPIC)
            buttons = flatten(channel.bot.sent[-1]["reply_markup"])
            cb, _ = callback(buttons[0][1])
            await channel._on_aiogram_callback(cb)
            await asyncio.sleep(0)
            self.assertEqual(len(adapter.prompts), 1)
            self.assertIn("#13", adapter.prompts[0])

    async def test_inherited_approval_respects_another_bots_denial_after_refresh(self):
        clock = StoreClock()
        shared = MemoryLog(clock=clock)
        a = MemoryStore("Claudebot", shared, clock=clock)
        b = MemoryStore("DeepSeek", shared, clock=clock)
        await a.start()
        await b.start()
        await approvals_mod.record_denial(a, REPO, 2, by="admin:1", source="card")
        # b has not seen a's denial yet; its inherited write must refresh first and fail.
        self.assertFalse(await approvals_mod.record_approval(
            b, REPO, 2, by="github:test-bot", source="inherited"))
        await a.refresh()
        self.assertFalse(approvals_mod.is_approved(a, REPO, 2))
        self.assertFalse(approvals_mod.is_approved(b, REPO, 2))

    async def test_an_open_card_and_a_decided_card_survive_a_channel_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel, watcher, client, adapter, _group = await make_env(tmp)
            await watcher.poll_once()
            client.issues = [_issue(490, "Open card")]
            await watcher.poll_once()
            open_buttons = flatten(channel.bot.sent[-1]["reply_markup"])
            client.issues.append(_issue(491, "Decided card"))
            await watcher.poll_once()
            decided_buttons = flatten(channel.bot.sent[-1]["reply_markup"])
            d, _ = callback(decided_buttons[1][1])
            await channel._on_aiogram_callback(d)

            # A fresh channel on the same state dir loads the persisted cards.
            channel2, _watcher2, _client2, adapter2, _group2 = await make_env(tmp)
            cards = [c for c in channel2._topic_cards.values() if c.kind == "approval"]
            self.assertEqual(len(cards), 2, cards)
            self.assertTrue(any(c.is_open for c in cards))
            # the dismissed card's second tap remains a no-op after restart
            again, _ = callback(decided_buttons[1][1])
            await channel2._on_aiogram_callback(again)
            await asyncio.sleep(0)
            self.assertEqual(adapter2.prompts, [])
            # the open card can still be approved after restart
            ok, _ = callback(open_buttons[0][1])
            await channel2._on_aiogram_callback(ok)
            await asyncio.sleep(0)
            self.assertEqual(len(adapter2.prompts), 1)
            self.assertIn("#490", adapter2.prompts[0])
            self.assertTrue(approvals_mod.is_approved(
                channel2.state_link.store, REPO, 490))

    async def test_queued_events_from_before_the_upgrade_come_out_as_cards_not_wakes(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel, watcher, client, adapter, _group = await make_env(tmp)
            await watcher.poll_once()                         # baseline empty
            watcher.state.monitor_pending["app"] = [
                "#14 Queued issue (issue)", "#15 Queued issue two (issue)"]
            outcome = await watcher.poll_once()
            self.assertEqual(adapter.prompts, [])
            self.assertEqual(outcome.turns_queued, 0)
            self.assertEqual(len(channel.bot.sent), 1, channel.bot.sent)
            self.assertIn("#14", channel.bot.sent[-1]["text"])
            self.assertIn("#15", channel.bot.sent[-1]["text"])


class InfoOnlyCommentNotificationTests(unittest.IsolatedAsyncioTestCase):
    async def test_comments_and_notifications_post_info_only_with_no_turn(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel, watcher, client, adapter, _group = await make_env(tmp)
            await _seed_link(channel, 34)
            now = time.time()
            stamp = _iso(now - 30)
            client.comments = [SimpleNamespace(
                id="c1", repo=REPO, number=34, author="alice", body="please look",
                created_at=stamp, updated_at=stamp,
                url=f"https://github.com/{REPO}/issues/34#issuecomment-c1")]
            client.notifs = [SimpleNamespace(
                id="n1", reason="mention", repo=REPO, subject_title="t",
                subject_type="Issue",
                subject_url=f"https://api.github.com/repos/{REPO}/issues/34",
                number=34, updated_at=_iso(now - 20))]
            await watcher.poll_once()
            self.assertEqual(adapter.prompts, [], "comments/notifications started a turn")
            posted = [(kw.get("chat_id"), kw.get("thread_id"), text)
                      for text, kw in channel.captured]
            self.assertTrue(any(cid == GROUP and tid == TOPIC and "please look" in text
                                and "information only" in text.lower()
                                for cid, tid, text in posted), posted)
            self.assertTrue(any(cid == GROUP and tid == TOPIC and "mentioned" in text.lower()
                                and "information only" in text.lower()
                                for cid, tid, text in posted), posted)

    async def test_an_unlinked_comment_goes_to_the_home_topic_with_no_turn(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel, watcher, client, adapter, _group = await make_env(tmp)
            now = time.time()
            stamp = _iso(now - 30)
            client.comments = [SimpleNamespace(
                id="c1", repo=REPO, number=34, author="alice", body="unlinked note",
                created_at=stamp, updated_at=stamp,
                url=f"https://github.com/{REPO}/issues/34#issuecomment-c1")]
            await watcher.poll_once()
            self.assertEqual(adapter.prompts, [])
            posted = [(kw.get("chat_id"), kw.get("thread_id"), text)
                      for text, kw in channel.captured]
            self.assertTrue(any(cid == GROUP and tid == TOPIC and "unlinked note" in text
                                and "information only" in text.lower()
                                for cid, tid, text in posted), posted)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
