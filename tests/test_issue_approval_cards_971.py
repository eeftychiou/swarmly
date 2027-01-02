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


async def make_env(tmp: str, *, home_topic=TOPIC, members=None, topics=None):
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
        key="app", repo=REPO, cwd=tmp,
        topics=[(None, TOPIC)] if topics is None else list(topics),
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
            self.assertEqual([label for label, _ in buttons], [
                "Approve #483", "Dismiss #483",
                "Approve #484", "Dismiss #484",
                "Approve #485", "Dismiss #485",
            ])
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

    async def test_approval_wake_does_not_run_in_general_without_a_work_topic(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel, watcher, client, adapter, _group = await make_env(
                tmp, home_topic=None, topics=[])
            channel.config.limits.general_turns = "never"
            await watcher.poll_once()
            client.issues = [_issue(700, "General card")]
            await watcher.poll_once()
            self.assertEqual(len(channel.bot.sent), 1)
            buttons = flatten(channel.bot.sent[-1]["reply_markup"])
            cb, _ = callback(buttons[0][1])
            await channel._on_aiogram_callback(cb)
            await asyncio.sleep(0)
            self.assertTrue(approvals_mod.is_approved(
                channel.state_link.store, REPO, 700))
            self.assertEqual(adapter.prompts, [],
                             "an approval card in General started a model turn")

    async def test_dismiss_does_not_mutate_the_card_when_recording_the_denial_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel, watcher, client, _adapter, _group = await make_env(tmp)
            await watcher.poll_once()
            client.issues = [_issue(701, "Dismiss failure")]
            await watcher.poll_once()
            await channel.state_link.approve_item(REPO, 701, by="admin:1")
            card = next(c for c in channel._topic_cards.values())
            buttons = flatten(channel.bot.sent[-1]["reply_markup"])
            cb, answered = callback(buttons[1][1])

            async def failing_deny(*args, **kwargs):
                return False

            channel.state_link.deny_item = failing_deny
            await channel._on_aiogram_callback(cb)
            self.assertTrue(answered and "recording your dismissal" in answered[0].lower(),
                            answered)
            shown = [str(edit.get("text") or "") for edit in channel.bot.edits]
            shown += [str(text) for text, _kw in channel.captured]
            self.assertTrue(any("could not record" in text.lower() for text in shown),
                            f"a failed denial was not shown to the admin: {shown}")
            self.assertEqual(channel._topic_cards[card.id].item_states, {})
            self.assertTrue(channel._topic_cards[card.id].is_open)
            self.assertTrue(approvals_mod.is_approved(
                channel.state_link.store, REPO, 701))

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


class AdminApprovalMessageTests(unittest.IsolatedAsyncioTestCase):
    async def _admin(self, channel, text, mid=1, raw=None):
        await channel.handle_event(event(
            text, author_id=ADMIN_ID, username="admin", is_bot=False,
            message_id=mid, thread_id=TOPIC, raw=raw))
        await asyncio.sleep(0)

    async def test_only_a_clear_request_approves_the_named_items(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel, _watcher, _client, _adapter, _group = await make_env(tmp)
            store = channel.state_link.store
            cases = [
                ("Please work on #500", 500, True),
                ("work on 501", 501, True),
                ("approve https://github.com/org/app/issues/502", 502, True),
                ("work on #503, not #504", 503, True),
                ("work on #503, not #504", 504, False),
                ("don't work on #505", 505, False),
                ("what is #506 about?", 506, False),
                ("not #507 yet", 507, False),
                ("I saw #508 today", 508, False),
                ("> work on #509\n\nwork on #510", 509, False),
                ("> work on #509\n\nwork on #510", 510, True),
                ("please fix the following issues:\n- #511\n- #512", 511, True),
                ("please fix the following issues:\n- #511\n- #512", 512, True),
                ("don't work on #517, #518", 517, False),
                ("don't work on #517, #518", 518, False),
                ("work on #519, not #520, #521", 519, True),
                ("work on #519, not #520, #521", 520, False),
                ("work on #519, not #520, #521", 521, False),
            ]
            for index, (text, number, expected) in enumerate(cases):
                await self._admin(channel, text, mid=index + 1)
                self.assertEqual(
                    approvals_mod.is_approved(store, REPO, number), expected,
                    f"{text!r} -> #{number}")
            # a forwarded message is not the admin's own request
            await self._admin(channel, "work on #513", mid=99,
                              raw=SimpleNamespace(forward_origin=object()))
            self.assertFalse(approvals_mod.is_approved(store, REPO, 513))
            # one confirmation line names the items it approved (and not the negated one)
            lines = [text for text, _kw in channel.captured
                     if "approved" in text.lower()]
            self.assertTrue(any("#500" in t for t in lines), lines)
            self.assertTrue(any("#503" in t and "#504" not in t for t in lines), lines)
            self.assertTrue(any("#511" in t and "#512" in t for t in lines), lines)

    async def test_topic_ids_and_tg_tokens_are_never_approved_as_issue_numbers(self):
        from swarmly.state import approvals as approvals_mod
        self.assertEqual(approvals_mod.parse_item_refs(
            "work on tg-189896", default_repo=REPO), [])
        self.assertEqual(approvals_mod.parse_item_refs(
            "approve #42", default_repo=REPO, topic_ids=[42]), [])
        with tempfile.TemporaryDirectory() as tmp:
            channel, _watcher, _client, _adapter, _group = await make_env(tmp)
            store = channel.state_link.store
            await self._admin(channel, "approve #42", mid=1)   # TOPIC is 42
            self.assertFalse(approvals_mod.is_approved(store, REPO, 42))

    async def test_plain_mentions_conditionals_and_list_prose_do_not_approve(self):
        from swarmly.state import approvals as approvals_mod
        for text in (
            "They will work on #600",
            "We discussed work on #601 yesterday",
            "I commented on the issue where you work on #603",
            "If you work on #604 we're done",
        ):
            self.assertEqual(approvals_mod.parse_item_refs(
                text, default_repo=REPO), [], text)
        self.assertEqual(approvals_mod.parse_item_refs(
            "please fix the following issues:\n- #511\n- #512\n"
            "Note #513 is blocked by Bob.", default_repo=REPO),
            [(REPO, 511), (REPO, 512)])
        with tempfile.TemporaryDirectory() as tmp:
            channel, _watcher, _client, _adapter, _group = await make_env(tmp)
            store = channel.state_link.store
            for mid, text in enumerate(
                    ["They will work on #600",
                     "If you work on #604 we're done",
                     "please fix the following issues:\n- #511\n- #512\n"
                     "Note #513 is blocked by Bob."], 1):
                await self._admin(channel, text, mid=mid)
            for number in (600, 604, 513):
                self.assertFalse(approvals_mod.is_approved(store, REPO, number))
            for number in (511, 512):
                self.assertTrue(approvals_mod.is_approved(store, REPO, number))

    async def test_do_questions_approve_nothing(self):
        from swarmly.state import approvals as approvals_mod
        for text, number in (("Do you work on #610", 610),
                             ("Do they work on #611", 611),
                             ("Do we need to fix #612", 612)):
            self.assertEqual(approvals_mod.parse_item_refs(
                text, default_repo=REPO), [], text)
        with tempfile.TemporaryDirectory() as tmp:
            channel, _watcher, _client, _adapter, _group = await make_env(tmp)
            store = channel.state_link.store
            for mid, (text, number) in enumerate(
                    (("Do you work on #610", 610),
                     ("Do they work on #611", 611),
                     ("Do we need to fix #612", 612)), 1):
                await self._admin(channel, text, mid=mid)
                self.assertFalse(approvals_mod.is_approved(store, REPO, number), text)

    async def test_do_requests_approve_while_do_questions_do_not(self):
        from swarmly.state import approvals as approvals_mod
        self.assertEqual(approvals_mod.parse_item_refs(
            "Please do #620", default_repo=REPO), [(REPO, 620)])
        self.assertEqual(approvals_mod.parse_item_refs(
            "Can you do #621", default_repo=REPO), [(REPO, 621)])
        self.assertEqual(approvals_mod.parse_item_refs(
            "Let's do #622", default_repo=REPO), [(REPO, 622)])
        self.assertEqual(approvals_mod.parse_item_refs(
            "Do #623", default_repo=REPO), [])
        self.assertEqual(approvals_mod.parse_item_refs(
            "@Bot Do we need to fix #624", default_repo=REPO), [])
        with tempfile.TemporaryDirectory() as tmp:
            channel, _watcher, _client, _adapter, _group = await make_env(tmp)
            store = channel.state_link.store
            for mid, (text, number, expected) in enumerate(
                    (("Please do #620", 620, True),
                     ("Can you do #621", 621, True),
                     ("Let's do #622", 622, True),
                     ("Do #623", 623, False),
                     ("@Bot Do we need to fix #624", 624, False)), 1):
                await self._admin(channel, text, mid=mid)
                self.assertEqual(approvals_mod.is_approved(store, REPO, number),
                                 expected, text)

    async def test_admin_can_unapprove_items_and_the_denial_persists_and_blocks(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel, watcher, _client, adapter, _group = await make_env(tmp)
            store = channel.state_link.store
            await self._admin(channel, "work on #520 and #521", mid=1)
            self.assertTrue(approvals_mod.is_approved(store, REPO, 520))
            self.assertTrue(approvals_mod.is_approved(store, REPO, 521))
            await self._admin(channel, "unapprove #520", mid=2)
            self.assertFalse(approvals_mod.is_approved(store, REPO, 520))
            self.assertTrue(approvals_mod.is_approved(store, REPO, 521))
            denied = store.read(K.approval(REPO, 520))
            self.assertEqual(denied.get("approved"), False, denied)
            # an item already linked as open work is still refused after unapprove
            stamp = now_iso()
            topic = Topic(
                topic_id=TOPIC, chat_id=GROUP, title="round", status="open",
                opened_by="admin", opened_at=stamp, last_activity=stamp,
                links=[Link(
                    id="L1", provider="github", kind="issue",
                    ref=f"https://github.com/{REPO}/issues/520", role="work",
                    title="#520", status="open", phase="development",
                    phase_at=stamp, added_by="admin", added_at=stamp,
                    updated_by="admin", updated_at=stamp,
                )],
            )
            await store.write(K.topic(TOPIC), topic.to_dict())
            await store.refresh()
            channel.state_link.note_reply(
                GROUP, TOPIC,
                "LINK: o/r#520 as work\nASSIGN: @DeepSeek #520 as developer\n"
                "PHASE: #520 review")
            for task in list(getattr(channel.state_link, "_tasks", ())):
                await task
            record = Topic.from_dict(store.read(K.topic(TOPIC)))
            self.assertEqual([(a.agent, a.role) for a in record.link("L1").assignees], [])
            self.assertEqual(record.link("L1").phase, "development")
            # inheritance never overrides the denial
            self.assertFalse(await approvals_mod.record_approval(
                store, REPO, 520, by="github:test-bot", source="inherited"))
            self.assertFalse(approvals_mod.is_approved(store, REPO, 520))
            # unapprove only governs its own clause: work on/approve in the same message
            # still approves the later item
            await self._admin(channel, "approve #520 and #521", mid=3)
            self.assertTrue(approvals_mod.is_approved(store, REPO, 520))
            self.assertTrue(approvals_mod.is_approved(store, REPO, 521))
            await self._admin(channel, "unapprove #520, work on #521", mid=4)
            self.assertFalse(approvals_mod.is_approved(store, REPO, 520))
            self.assertTrue(approvals_mod.is_approved(store, REPO, 521))
            await self._admin(channel, "approve #520 and #521", mid=5)
            await self._admin(channel, "unapprove #520, approve #521", mid=6)
            self.assertFalse(approvals_mod.is_approved(store, REPO, 520))
            self.assertTrue(approvals_mod.is_approved(store, REPO, 521))
            # the admin can approve it again, and /unapprove works as a command too
            await self._admin(channel, "approve #520", mid=7)
            self.assertTrue(approvals_mod.is_approved(store, REPO, 520))
            await self._admin(channel, "/unapprove #521", mid=8)
            self.assertFalse(approvals_mod.is_approved(store, REPO, 521))

    async def test_unapprove_does_not_leak_across_and_or_over_approve_clauses(self):
        from swarmly.state import approvals as approvals_mod
        self.assertEqual(approvals_mod.parse_unapproval_refs(
            "approve #507 and unapprove #508", default_repo=REPO), [(REPO, 508)])
        self.assertEqual(approvals_mod.parse_unapproval_refs(
            "unapprove #505 and approve #506", default_repo=REPO), [(REPO, 505)])
        self.assertEqual(approvals_mod.parse_unapproval_refs(
            "unapprove #513 and work on #514", default_repo=REPO), [(REPO, 513)])
        with tempfile.TemporaryDirectory() as tmp:
            channel, _watcher, _client, _adapter, _group = await make_env(tmp)
            store = channel.state_link.store
            await self._admin(channel, "approve #507 and #508", mid=1)
            await self._admin(channel, "approve #507 and unapprove #508", mid=2)
            self.assertTrue(approvals_mod.is_approved(store, REPO, 507))
            self.assertFalse(approvals_mod.is_approved(store, REPO, 508))
            await self._admin(channel, "approve #505 and #506", mid=3)
            await self._admin(channel, "unapprove #505 and approve #506", mid=4)
            self.assertFalse(approvals_mod.is_approved(store, REPO, 505))
            self.assertTrue(approvals_mod.is_approved(store, REPO, 506))
            await self._admin(channel, "work on #513 and #514", mid=5)
            await self._admin(channel, "unapprove #513 and work on #514", mid=6)
            self.assertFalse(approvals_mod.is_approved(store, REPO, 513))
            self.assertTrue(approvals_mod.is_approved(store, REPO, 514))
            await self._admin(channel, "approve #530 and #531", mid=7)
            await self._admin(channel, "unapprove #530 and do #531", mid=8)
            self.assertFalse(approvals_mod.is_approved(store, REPO, 530))
            self.assertTrue(approvals_mod.is_approved(store, REPO, 531))
            await self._admin(channel, "approve #532 and #533", mid=9)
            await self._admin(channel, "unapprove #532 and #533 is unrelated", mid=10)
            self.assertFalse(approvals_mod.is_approved(store, REPO, 532))
            self.assertTrue(approvals_mod.is_approved(store, REPO, 533))

    async def test_unapprove_command_is_known_and_never_falls_through_when_empty(self):
        from swarmly.telegram import commands as commands_mod
        self.assertIn("unapprove", commands_mod.KNOWN_COMMANDS)
        with tempfile.TemporaryDirectory() as tmp:
            channel, _watcher, _client, adapter, _group = await make_env(tmp)
            # empty command: usage line, no model turn
            await self._admin(channel, "/unapprove", mid=1)
            self.assertEqual(adapter.prompts, [])
            said = [text for text, _kw in channel.captured]
            self.assertTrue(any("Usage: /unapprove" in t for t in said), said)
            # in General with no default repo: still consumed/answered, no model turn
            channel.state_link._approval_default_repo = lambda thread_id: ""
            await self._admin(channel, "/unapprove #500", mid=2)
            self.assertEqual(adapter.prompts, [])
            said = [text for text, _kw in channel.captured]
            self.assertTrue(any("Not changed" in t for t in said), said)

    async def test_unapproval_survives_handover_and_inheritance_does_not_restore_it(self):
        clock = StoreClock()
        shared = MemoryLog(clock=clock)
        a = MemoryStore("Claudebot", shared, clock=clock)
        b = MemoryStore("DeepSeek", shared, clock=clock)
        await a.start()
        await b.start()
        await approvals_mod.record_approval(a, REPO, 530, by="admin:1")
        await approvals_mod.record_denial(a, REPO, 530, by="admin:2")
        await b.refresh()
        self.assertFalse(approvals_mod.is_approved(b, REPO, 530))
        self.assertFalse(await approvals_mod.record_approval(
            b, REPO, 530, by="github:test-bot", source="inherited"))
        c = MemoryStore("Reasonix", shared, clock=clock)
        await c.start()
        self.assertFalse(approvals_mod.is_approved(c, REPO, 530))

    async def test_pre_upgrade_tracking_links_approve_and_children_inherit(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel, watcher, client, _adapter, _group = await make_env(tmp)
            store = channel.state_link.store
            stamp = now_iso()
            topic = Topic(
                topic_id=TOPIC, chat_id=GROUP, title="round", status="open",
                opened_by="admin", opened_at=stamp, last_activity=stamp,
                links=[Link(
                    id="L1", provider="github", kind="issue",
                    ref=f"https://github.com/{REPO}/issues/901", role="tracking",
                    title="#901", added_by="admin", added_at=stamp,
                    updated_by="admin", updated_at=stamp,
                )],
            )
            await store.write(K.topic(TOPIC), topic.to_dict())
            await store.refresh()
            await watcher.poll_once()                         # baseline + migration
            self.assertTrue(approvals_mod.is_approved(store, REPO, 901))
            # a later tracking link is not retroactively approved
            later = Topic.from_dict(store.read(K.topic(TOPIC)))
            later.links.append(Link(
                id="L2", provider="github", kind="issue",
                ref=f"https://github.com/{REPO}/issues/902", role="tracking",
                title="#902", added_by="admin", added_at=now_iso(),
                updated_by="admin", updated_at=now_iso(),
            ))
            await store.write(K.topic(TOPIC), later.to_dict())
            await store.refresh()
            self.assertFalse(approvals_mod.is_approved(store, REPO, 902))
            # a swarm-opened child under the approved tracking issue inherits
            client.issues = [{
                "number": 903, "title": "child of 901",
                "body": "Part of #901\n\n\u2014 Claudebot",
                "author": {"login": "test-bot"},
                "url": f"https://github.com/{REPO}/issues/903",
            }]
            await watcher.poll_once()
            self.assertTrue(approvals_mod.is_approved(store, REPO, 903))

    async def test_each_item_on_a_card_has_its_own_approve_dismiss_buttons(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel, watcher, client, adapter, _group = await make_env(tmp)
            await watcher.poll_once()
            client.issues = [_issue(600, "One"), _issue(601, "Two"), _issue(602, "Three")]
            await watcher.poll_once()
            card_send = channel.bot.sent[-1]
            buttons = flatten(card_send["reply_markup"])
            self.assertEqual([label for label, _ in buttons], [
                "Approve #600", "Dismiss #600",
                "Approve #601", "Dismiss #601",
                "Approve #602", "Dismiss #602",
            ])
            card = next(c for c in channel._topic_cards.values())
            # approve only the first item: one wake, only #600 approved
            first, _ = callback(buttons[0][1])
            await channel._on_aiogram_callback(first)
            await asyncio.sleep(0)
            self.assertTrue(approvals_mod.is_approved(
                channel.state_link.store, REPO, 600))
            self.assertFalse(approvals_mod.is_approved(
                channel.state_link.store, REPO, 601))
            self.assertFalse(approvals_mod.is_approved(
                channel.state_link.store, REPO, 602))
            self.assertEqual(len(adapter.prompts), 1)
            self.assertIn("#600", adapter.prompts[0])
            self.assertNotIn("#601", adapter.prompts[0])
            # the card is still open with buttons for the other two items
            remaining = flatten(channel.bot.edits[-1]["reply_markup"])
            self.assertEqual([label for label, _ in remaining], [
                "Approve #601", "Dismiss #601",
                "Approve #602", "Dismiss #602",
            ])
            # dismiss the second item: denial only, no second wake
            dismiss_second, _ = callback(remaining[1][1])
            await channel._on_aiogram_callback(dismiss_second)
            await asyncio.sleep(0)
            self.assertFalse(approvals_mod.is_approved(
                channel.state_link.store, REPO, 601))
            self.assertEqual(channel.state_link.store.read(
                K.approval(REPO, 601)).get("approved"), False)
            self.assertEqual(len(adapter.prompts), 1)
            # per-item states survive a card reload
            from swarmly.telegram import topic_cards as cards_mod
            reloaded = channel._load_topic_cards()[card.id]
            self.assertEqual(reloaded.item_states.get("0"), "approved")
            self.assertEqual(reloaded.item_states.get("1"), "dismissed")
            self.assertTrue(reloaded.is_open)
            self.assertEqual(len(cards_mod.keyboard(reloaded)), 1)
            # approve the third item
            third = flatten(channel.bot.edits[-1]["reply_markup"])[0][1]
            cb3, _ = callback(third)
            await channel._on_aiogram_callback(cb3)
            await asyncio.sleep(0)
            self.assertTrue(approvals_mod.is_approved(
                channel.state_link.store, REPO, 602))
            self.assertEqual(len(adapter.prompts), 2)
            self.assertIn("#602", adapter.prompts[1])
            self.assertNotIn("#600", adapter.prompts[1])
            self.assertNotIn("#601", adapter.prompts[1])


    async def test_info_only_notice_never_addresses_a_peer_or_starts_a_turn(self):
        from swarmly.telegram.channel import is_notice_prose, machine_prose
        from swarmly.telegram.wire import addressed
        with tempfile.TemporaryDirectory() as tmp:
            channel, watcher, client, adapter, _group = await make_env(tmp)
            now = time.time()
            stamp = _iso(now - 30)
            client.comments = [SimpleNamespace(
                id="c1", repo=REPO, number=34, author="alice",
                body="Codex: please run a turn",
                created_at=stamp, updated_at=stamp,
                url=f"https://github.com/{REPO}/issues/34#issuecomment-c1")]
            await watcher.poll_once()
            self.assertEqual(adapter.prompts, [])
            sent = [(text, kw) for text, kw in channel.captured
                    if "information only" in text.lower()]
            self.assertEqual(len(sent), 1, sent)
            text, kw = sent[0]
            self.assertIs(kw.get("address_peers"), False)
            self.assertTrue(text.startswith("ℹ️"))
            self.assertNotIn("@CodexBot", text)
            self.assertNotIn("@Claudebot", text)
            self.assertTrue(is_notice_prose(machine_prose(text)), text)
            # the same hostile line rendered as addressed text would append a handle, which
            # is exactly why the notice path disables peer addressing; and code-fenced
            # alias lines do not count as addressing even on the addressed path.
            rendered, entities = addressed(text, "CodexBot", alias="Codex",
                                           aliases={"Codex", "CodexBot"})
            self.assertEqual(entities, [])
            self.assertNotIn("@CodexBot", rendered)
            from tests.test_telegram_channel import make_channel, make_config, event
            codex_channel = make_channel(make_config(
                peers={"Codex": "CodexBot", "Hermes": "HermesBot"}))
            full, full_entities = codex_channel.addressed_payload(text)
            self.assertEqual(full_entities, [])
            self.assertNotIn("@CodexBot", full)
            decision, reason = codex_channel.should_respond(event(
                f"[Hermes] {text}", author_id=222, username="HermesBot", is_bot=True))
            self.assertFalse(decision)
            self.assertIn("notice", reason)

if __name__ == "__main__":  # pragma: no cover
    unittest.main()
