"""Acceptance tests for #1014: work the admin asked for in a topic.

Rule 1: an admin's clear work request in a topic approves the GitHub issues a swarm account
files in the topic's own project repo during the turn that answers it.  Rule 3: inheritance
is checked at link time (before any GitHub poll) for swarm-authored children.  Rule 4: a new
tracking issue with no approved parent appears on the approval card too.
"""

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
from swarmly.state.store import MemoryLog, MemoryStore
from swarmly.telegram.adapters.base import AdapterReply
from swarmly.telegram.config import GitHubSettings, ProjectSettings
from swarmly.telegram.projects import ProjectRouter
from tests.aio import run
from tests.test_state_store import Clock as StoreClock, FakeGroup
from tests.test_swarm_projects import _make_store_channel
from tests.test_telegram_channel import ADMIN_ID, GROUP, event
from tests.test_topic_cards import CardBot, callback, flatten

REPO = "o/r"
TOPIC = 55


def _iso(epoch: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch))


def _admin(text: str, *, mid: int = 1, thread_id: int = TOPIC, **kw):
    return event(text, author_id=ADMIN_ID, username="admin", is_bot=False,
                 message_id=mid, thread_id=thread_id, **kw)


class TurnAdapter:
    """An adapter whose turn may file issues and returns the coordinator's reply."""

    def __init__(self, reply: str, on_respond=None):
        self.reply = reply
        self.on_respond = on_respond
        self.prompts = []

    def transcript_roots(self):
        return []

    def accepts_explicit_username_delivery(self):
        return False

    async def respond(self, message):
        self.prompts.append(message.text or "")
        if self.on_respond is not None:
            self.on_respond(message)
        return AdapterReply(text=self.reply, ok=True)


class FakeGitHub:
    """GitHub item metadata for the transport's link-time and turn checks."""

    def __init__(self):
        self.items = {}
        self.issues = []
        self.prs = []

    def add(self, repo, number, *, author="test-bot", body="", created_at=None,
            is_pr=False, state="open"):
        self.items[(str(repo).lower(), int(number))] = {
            "author": author,
            "body": body,
            "created_at": _iso(time.time() if created_at is None else created_at),
            "is_pr": bool(is_pr),
            "state": state,
        }

    def item_meta(self, repo, number):
        return self.items.get((str(repo).lower(), int(number)))

    def open_issues(self, repo, limit=100):
        return list(self.issues)

    def open_prs(self, repo, limit=30):
        return list(self.prs)

    def open_pr_checks(self, repo, limit=30):
        return []

    def notifications(self, repo=None):
        return []

    def issues_with_label(self, repo, label, state="all"):
        return []

    def issue_comments(self, repo, since=None):
        return []

    def issue_view(self, repo, number):
        return None

    def pr_view(self, repo, number):
        return None

    def mark_notification_read(self, notif_id):
        return True


async def make_env(tmp: str, *, topic: int = TOPIC, repo: str = REPO,
                   alias: str = "Claudebot", peers=None):
    clock = StoreClock()
    group = FakeGroup(clock)
    channel = _make_store_channel(
        tmp_dir=Path(tmp), alias=alias, bot_name="Claude_obot",
        role="coordinator", group=group, peers=peers,
        projects={"app": {"repo": repo, "topics": [topic],
                          "members": {alias: {"roles": ["coordinator"]}}}},
        workspace={"root": tmp},
        fake_add_clone=False,
    )
    await channel.state_link.store.start()
    await channel.state_link.store.claim_lease(10 ** 6)
    channel.config.github = GitHubSettings(
        login="test-bot", logins=["test-bot"], poll_minutes=5, backlog_hours=24)
    channel.is_coordinator = lambda **_kw: True
    channel.project_auto_pause_reason = lambda key, now=None: ""
    client = FakeGitHub()
    channel._gh_client = client
    channel.topics.remember(GROUP, topic, "round")
    sent = []

    async def send(text, **kwargs):
        sent.append((str(text), kwargs))
        return SimpleNamespace(message_id=1)

    channel.send = send
    channel.captured = sent
    channel.bot = CardBot()
    project = ProjectSettings(
        key="app", repo=repo, cwd=tmp, topics=[(None, topic)],
        members={alias: {"roles": ["coordinator"]}})
    channel.effective_projects = lambda: {"app": project}
    channel.config.projects = {"app": project}
    channel.router = ProjectRouter([project], GROUP)
    channel._own_briefs = []
    channel._run_own_task = (
        lambda text, chat, thread, name: channel._own_briefs.append(str(text)))
    return channel, client, group, sent


async def drain(channel):
    tasks = list(getattr(channel.state_link, "_tasks", ()) or ())
    if tasks:
        await asyncio.gather(*tasks)


def _topic_data(channel):
    return channel.state_link.store.read(K.topic(TOPIC)) or {}


def _refs(channel):
    return [link.get("ref") for link in _topic_data(channel).get("links") or []]


def _create_issue_reply(client, *, numbers, repo=REPO, author="test-bot",
                        body_for=None):
    def filed(_message):
        for number in numbers:
            client.add(repo, number, author=author,
                       body=(body_for(number) if callable(body_for) else ""))

    return filed


class AdminRequestApprovalTests(unittest.IsolatedAsyncioTestCase):
    async def test_admin_request_tracking_and_child_filed_in_turn_both_link(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel, client, _group, sent = await make_env(
                tmp, peers={"DeepSeek": "DeepSeekBot"})
            reply = ("LINK: #512 as tracking\nLINK: #513 as work\n"
                     "ASSIGN: @DeepSeek #513 as developer\nPHASE: #513 review")
            adapter = TurnAdapter(
                reply,
                on_respond=_create_issue_reply(
                    client, numbers=[512, 513],
                    body_for=lambda n: "Part of #512" if n == 513 else "Tracking"))
            channel._adapter_for = lambda chat, thread: adapter
            await channel.handle_event(
                _admin("Please work on the presshub export worker", mid=101))
            await drain(channel)

            refs = _refs(channel)
            self.assertIn("https://github.com/o/r/issues/512", refs)
            self.assertIn("https://github.com/o/r/issues/513", refs)
            self.assertFalse(
                any("Registry refused" in text for text, _kw in sent), sent)
            work = next(link for link in _topic_data(channel)["links"]
                        if str(link.get("ref")).endswith("/513"))
            self.assertEqual(work.get("phase"), "review")
            self.assertEqual(
                [(a.get("agent"), a.get("as")) for a in work.get("assignees") or []],
                [("DeepSeek", "developer")])
            for number in (512, 513):
                rec = channel.state_link.store.read(K.approval(REPO, number))
                self.assertIsInstance(rec, dict, number)
                self.assertTrue(rec.get("approved"), number)
                from_message = rec.get("from_message") or {}
                self.assertEqual(from_message.get("message_id"), 101, rec)
                self.assertEqual(from_message.get("thread_id"), TOPIC, rec)

    async def test_peer_turn_transport_wake_and_own_brief_approve_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel, client, _group, sent = await make_env(
                tmp, peers={"Codex": "CodexBot"})
            reply = ("LINK: #521 as work\nLINK: #522 as work\nLINK: #523 as work\n"
                     "LINK: #524 as work")
            adapter = TurnAdapter(
                reply,
                on_respond=_create_issue_reply(
                    client, numbers=[521, 522, 523, 524]))
            channel._adapter_for = lambda chat, thread: adapter
            # A peer's message, a transport wake and an own brief all share the request
            # wording, and none of them carries the admin's authority.
            peer_event = event("Please work on #521 @Claude_obot", author_id=202,
                               username="CodexBot", is_bot=True, message_id=1,
                               thread_id=TOPIC)
            await channel.handle_event(peer_event)
            await drain(channel)
            wake = _admin("Please work on the export worker", mid=2)
            wake.self_task = True
            await channel.handle_event(wake)
            await drain(channel)
            own = _admin("Please work on the export worker", mid=3)
            own.self_task = True
            await channel.handle_event(own)
            await drain(channel)
            self.assertEqual(len(adapter.prompts), 3,
                             "the peer, wake and own-brief turns did not all run")
            self.assertEqual(_refs(channel), [])
            for number in (521, 522, 523, 524):
                self.assertFalse(
                    approvals_mod.is_approved(channel.state_link.store, REPO, number))

    async def test_non_swarm_author_other_repo_and_existing_issue_are_not_approved(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel, client, _group, _sent = await make_env(tmp)
            # existing issue: created long before this turn
            client.add(REPO, 530, author="test-bot",
                       created_at=time.time() - 3600)
            reply = ("LINK: #530 as work\nLINK: #531 as work\n"
                     "LINK: other/repo#532 as work")
            adapter = TurnAdapter(
                reply,
                on_respond=lambda _m: (
                    client.add(REPO, 531, author="stranger"),
                    client.add("other/repo", 532, author="test-bot")))
            channel._adapter_for = lambda chat, thread: adapter
            await channel.handle_event(
                _admin("Please work on the export worker", mid=1))
            await drain(channel)
            self.assertEqual(len(adapter.prompts), 1)
            self.assertEqual(_refs(channel), [])
            for repo, number in ((REPO, 530), (REPO, 531), ("other/repo", 532)):
                self.assertFalse(
                    approvals_mod.is_approved(channel.state_link.store, repo, number))

    async def test_an_admin_question_approves_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel, client, _group, _sent = await make_env(tmp)
            reply = "LINK: #541 as work"
            adapter = TurnAdapter(
                reply,
                on_respond=_create_issue_reply(client, numbers=[541]))
            channel._adapter_for = lambda chat, thread: adapter
            await channel.handle_event(
                _admin("What do you think about the export worker?", mid=1))
            await drain(channel)
            self.assertEqual(len(adapter.prompts), 1)
            self.assertEqual(_refs(channel), [])
            self.assertFalse(
                approvals_mod.is_approved(channel.state_link.store, REPO, 541))

    async def test_quoted_text_approves_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel, client, _group, _sent = await make_env(tmp)
            reply = "LINK: #551 as work"
            adapter = TurnAdapter(
                reply,
                on_respond=_create_issue_reply(client, numbers=[551]))
            channel._adapter_for = lambda chat, thread: adapter
            await channel.handle_event(
                _admin("> Please work on the export worker\n\nWhat next?", mid=1))
            await drain(channel)
            self.assertEqual(len(adapter.prompts), 1)
            self.assertEqual(_refs(channel), [])
            self.assertFalse(
                approvals_mod.is_approved(channel.state_link.store, REPO, 551))

    async def test_discussion_message_approves_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel, client, _group, _sent = await make_env(tmp)
            adapter = TurnAdapter(
                "LINK: #552 as work",
                on_respond=_create_issue_reply(client, numbers=[552]))
            channel._adapter_for = lambda chat, thread: adapter
            await channel.handle_event(
                _admin("Let's discuss the export worker", mid=1))
            await drain(channel)
            self.assertEqual(len(adapter.prompts), 1)
            self.assertEqual(_refs(channel), [])
            self.assertFalse(
                approvals_mod.is_approved(channel.state_link.store, REPO, 552))

    async def test_a_status_line_from_the_admin_approves_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel, client, _group, _sent = await make_env(tmp)
            adapter = TurnAdapter(
                "LINK: #555 as work",
                on_respond=_create_issue_reply(client, numbers=[555]))
            channel._adapter_for = lambda chat, thread: adapter
            await channel.handle_event(_admin("Design done", mid=1))
            await drain(channel)
            self.assertEqual(len(adapter.prompts), 1)
            self.assertEqual(_refs(channel), [])
            self.assertFalse(
                approvals_mod.is_approved(channel.state_link.store, REPO, 555))

    async def test_a_pull_request_is_not_approved_by_rule_1(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel, client, _group, _sent = await make_env(tmp)

            def filed(_message):
                client.add(REPO, 580, author="test-bot", is_pr=True)

            adapter = TurnAdapter(
                f"LINK: https://github.com/{REPO}/pull/580 as work",
                on_respond=filed)
            channel._adapter_for = lambda chat, thread: adapter
            await channel.handle_event(
                _admin("Please work on the export worker", mid=1))
            await drain(channel)
            self.assertEqual(len(adapter.prompts), 1)
            self.assertEqual(_refs(channel), [])
            self.assertFalse(
                approvals_mod.is_approved(channel.state_link.store, REPO, 580))

    async def test_an_explicit_denial_wins_over_the_turn_approval(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel, client, _group, _sent = await make_env(tmp)
            await channel.state_link.deny_item(REPO, 570, by="admin:1",
                                               source="card")
            adapter = TurnAdapter(
                "LINK: #570 as work",
                on_respond=_create_issue_reply(client, numbers=[570]))
            channel._adapter_for = lambda chat, thread: adapter
            await channel.handle_event(
                _admin("Please work on the export worker", mid=1))
            await drain(channel)
            self.assertEqual(len(adapter.prompts), 1)
            self.assertEqual(_refs(channel), [])
            self.assertTrue(approvals_mod.is_denied(channel.state_link.store,
                                                    REPO, 570))
            self.assertFalse(
                approvals_mod.is_approved(channel.state_link.store, REPO, 570))

    async def test_approved_item_posts_no_approval_card_and_leaves_other_gates_alone(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel, client, _group, _sent = await make_env(tmp)
            adapter = TurnAdapter(
                "LINK: #561 as work",
                on_respond=_create_issue_reply(client, numbers=[561]))
            channel._adapter_for = lambda chat, thread: adapter
            await channel.handle_event(
                _admin("Please work on the export worker", mid=1))
            await drain(channel)
            self.assertTrue(
                approvals_mod.is_approved(channel.state_link.store, REPO, 561))
            # Only the item approval is written: no protected-path/governance approval.
            self.assertIsNone(channel.state_link.store.read("governance/approvals"))
            self.assertEqual(getattr(channel, "_approvals", {}), {})
            # A protected-path PR still needs the admin's head approval: item approval
            # does not stand in for it.
            from swarmly.telegram import governance as gov
            head = "a" * 40
            channel.config.governance.protected_paths = ["AGENTS.md"]
            self.assertFalse(gov.has_approval(channel._approvals, head,
                                              pr_repo=REPO, pr_number=561))
            card = await channel._approval_check_pr(
                REPO, 561,
                view={"head": head, "files": ["AGENTS.md"], "state": "OPEN",
                      "title": "Protected change", "author": "test-bot",
                      "mergeable": "MERGEABLE",
                      "branch": "reasonix/561", "url": f"https://github.com/{REPO}/pull/561"},
                place=(GROUP, TOPIC))
            self.assertIsNotNone(card, "a protected-path PR needs its own approval card")
            channel.bot.sent.clear()          # ignore the protected-path card just posted
            # A poll seeing the already-approved new item posts no card and no inbox link.
            channel.config.limits.admin_inbox_topic_id = 50
            watcher = GitHubWatcher(channel.config, client=client,
                                    state_path=Path(tmp) / "poll.json",
                                    channel=channel)
            watcher._may_poll = lambda: True

            async def delivered(*_a, **_k):
                return AdapterReply(text="ok", ok=True)

            watcher._deliver = delivered
            await watcher.poll_once()
            client.issues = [{
                "number": 561, "title": "Export worker", "body": "",
                "author": {"login": "test-bot"},
                "url": f"https://github.com/{REPO}/issues/561"}]
            await watcher.poll_once()
            self.assertEqual(channel.bot.sent, [],
                             "an already-approved item posted an approval card")
            inbox = [m for m in channel.bot.sent
                     if m.get("message_thread_id") == 50]
            self.assertEqual(inbox, [], "an already-approved item posted an inbox link")


class LinkTimeInheritanceTests(unittest.IsolatedAsyncioTestCase):
    async def test_child_of_approved_parent_links_before_any_poll(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel, client, _group, _sent = await make_env(
                tmp, peers={"DeepSeek": "DeepSeekBot"})
            await channel.state_link.approve_item(REPO, 700, by="admin:1")
            client.add(REPO, 701, author="test-bot", body="Part of #700")
            channel.state_link.note_reply(
                GROUP, TOPIC,
                "LINK: #701 as work\nASSIGN: @DeepSeek #701 as developer\n"
                "PHASE: #701 development")
            await drain(channel)
            self.assertIn("https://github.com/o/r/issues/701", _refs(channel))
            rec = channel.state_link.store.read(K.approval(REPO, 701))
            self.assertTrue(isinstance(rec, dict) and rec.get("approved"))
            self.assertEqual(rec.get("source"), "inherited")
            self.assertEqual(rec.get("inherited_from"), f"{REPO}#700")
            work = next(link for link in _topic_data(channel)["links"]
                        if str(link.get("ref")).endswith("/701"))
            self.assertEqual(work.get("phase"), "development")
            self.assertEqual(
                [(a.get("agent"), a.get("as")) for a in work.get("assignees") or []],
                [("DeepSeek", "developer")])

    async def test_child_of_unapproved_or_dismissed_parent_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel, client, _group, _sent = await make_env(tmp)
            client.add(REPO, 703, author="test-bot", body="Part of #702")
            client.add(REPO, 705, author="test-bot", body="Part of #704")
            await channel.state_link.deny_item(REPO, 704, by="admin:1")
            channel.state_link.note_reply(
                GROUP, TOPIC, "LINK: #703 as work\nLINK: #705 as work")
            await drain(channel)
            self.assertEqual(_refs(channel), [])
            for number in (703, 705):
                self.assertFalse(
                    approvals_mod.is_approved(channel.state_link.store, REPO, number))

    async def test_child_with_its_own_denial_does_not_inherit(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel, client, _group, _sent = await make_env(tmp)
            await channel.state_link.approve_item(REPO, 710, by="admin:1")
            await channel.state_link.deny_item(REPO, 711, by="admin:1")
            client.add(REPO, 711, author="test-bot", body="Part of #710")
            channel.state_link.note_reply(GROUP, TOPIC, "LINK: #711 as work")
            await drain(channel)
            self.assertEqual(_refs(channel), [])
            self.assertFalse(
                approvals_mod.is_approved(channel.state_link.store, REPO, 711))

    async def test_unreadable_github_keeps_the_child_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel, client, _group, _sent = await make_env(tmp)
            await channel.state_link.approve_item(REPO, 720, by="admin:1")
            client.add(REPO, 721, author="test-bot", body="Part of #720")
            client.item_meta = lambda repo, number: None
            channel.state_link.note_reply(GROUP, TOPIC, "LINK: #721 as work")
            await drain(channel)
            self.assertEqual(_refs(channel), [])


class TrackingIssueCardTests(unittest.IsolatedAsyncioTestCase):
    async def test_new_tracking_issue_gets_a_card_and_its_approved_child_inherits(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel, client, _group, _sent = await make_env(tmp)
            adapter = TurnAdapter("noted")
            channel._adapter_for = lambda chat, thread: adapter
            watcher = GitHubWatcher(channel.config, client=client,
                                    state_path=Path(tmp) / "poll.json",
                                    channel=channel)
            watcher._may_poll = lambda: True

            async def delivered(*_a, **_k):
                return AdapterReply(text="ok", ok=True)

            watcher._deliver = delivered
            await watcher.poll_once()                         # baseline: empty

            client.issues = [{
                "number": 800, "title": "Tracking: export worker", "body": "",
                "labels": [{"name": "tracking"}],
                "author": {"login": "test-bot"},
                "url": f"https://github.com/{REPO}/issues/800"}]
            await watcher.poll_once()
            self.assertTrue(channel.bot.sent, "a new tracking issue got no card")
            card = channel.bot.sent[-1]
            self.assertIn("#800", card["text"])
            buttons = flatten(card["reply_markup"])
            self.assertIn("Approve #800", [label for label, _ in buttons])
            # approving the tracking issue by card lets its swarm child inherit
            approve = next(data for label, data in buttons if label == "Approve #800")
            press, _answered = callback(approve)
            await channel._on_aiogram_callback(press)
            await asyncio.sleep(0)
            self.assertTrue(
                approvals_mod.is_approved(channel.state_link.store, REPO, 800))
            client.issues.append({
                "number": 801, "title": "Child slice",
                "body": "Part of #800\n\n\u2014 Claudebot",
                "author": {"login": "test-bot"},
                "url": f"https://github.com/{REPO}/issues/801"})
            await watcher.poll_once()
            self.assertTrue(
                approvals_mod.is_approved(channel.state_link.store, REPO, 801))
            # the child was approved by inheritance, so it posted no card of its own
            card_texts = [entry["text"] for entry in channel.bot.sent]
            self.assertFalse(any("#801" in text for text in card_texts), card_texts)


class AdminRequestClassifierTests(unittest.TestCase):
    def test_clear_requests_approve_and_questions_discussions_and_quotes_do_not(self):
        for text in (
            "Please work on the export worker",
            "work on the export worker",
            "Please create the tracking issue and slices",
            "Can you file the issues for this?",
            "Yes, go ahead",
            "Go ahead and file the issues",
            "Okay, go ahead and work on it",
            "Please work on the export worker, not the old one",
            "Please work on the export worker and don't touch billing",
            "Please fix the export worker",
            "Please fix the failed job",
            "Please review the updated PR",
            "Please add a feed endpoint",
            "Can you fix the failed test?",
            "Please fix what is broken",
            "Fix the failed job",
            "Review the options",
            "Plan the migration",
            "Implement the export worker",
            "work on #500",
            "work on 501",
            "work on X",
            "Please fix the following issues:",
            "@Claude_obot yes, go ahead",
            "Please do it",
            "Do it",
        ):
            self.assertTrue(approvals_mod.is_work_request(text), text)
        for text in (
            "What do you think about the export worker?",
            "Let's discuss the export worker",
            "We discussed work on the export worker yesterday",
            "They will work on the export worker",
            "If you work on the export worker we're done",
            "Please do not work on the export worker",
            "don't work on the export worker",
            "> Please work on the export worker",
            '"Please work on the export worker"',
            "```\nPlease work on the export worker\n```",
            "/topic #55",
            "",
            # Declarative statements that start with a work-action word (#1014 review)
            "Plan looks good",
            "Fix is in progress",
            "Design is unclear",
            "Work on X was discussed earlier",
            "Fix works",
            "Design fails",
            "Work on the export worker started yesterday",
            "Plan approved",
            "Fix has been deployed",
            "Design done",
            "Fix pending",
            "Work on X done",
            "Build green",
            "Review complete",
            "Fix in progress",
            "Work on X, Y, and Z is in progress",
            "Plan for X and Y looks good",
            "Work on X, design is unclear",
            "Work on X and design is unclear",
            "Plan that looks good",
            "Design that is unclear",
            "Work on X is next",
            "Work on X will happen",
            "Please work on the export worker. Actually don't.",
            "Please work on the export worker, never mind.",
            "Open issue: auth timeout",
            "Open the issue: auth timeout",
            "Design notes: auth timeout",
            "Design notes",
            "Plan revised",
            "Build succeeded",
            "Work on X revised yesterday",
            "Review pending PRs",
            "Build passing",
            "Review underway",
            "Plan for X and Y",
            "Design notes for parser",
            "Open question about auth",
            "Review open PRs",
            "Plan open PRs",
            "Fix bug",
            "Create tracking issue",
            "Please fix",
            "Please work on",
        ):
            self.assertFalse(approvals_mod.is_work_request(text), text)

    def test_automatic_sources_never_override_a_dismissal(self):
        clock = StoreClock()
        store = MemoryStore("Claudebot", MemoryLog(clock=clock), clock=clock)

        async def go():
            await store.start()
            await approvals_mod.record_denial(store, REPO, 900, by="admin:1",
                                              source="card")
            return (
                await approvals_mod.record_approval(
                    store, REPO, 900, by="github:test-bot", source="inherited",
                    inherited_from=f"{REPO}#1"),
                await approvals_mod.record_approval(
                    store, REPO, 900, by="admin:1", source="admin-topic-request",
                    from_message={"message_id": 5}),
                approvals_mod.is_approved(store, REPO, 900),
            )

        inherited, turn, still_denied = asyncio.run(go())
        self.assertFalse(inherited)
        self.assertFalse(turn)
        self.assertFalse(still_denied)

    def test_github_client_item_meta_reads_author_body_creation_and_kind(self):
        from unittest.mock import patch
        from swarmly.github.client import GitHubClient
        client = GitHubClient(token_env="TEST_GH_TOKEN")
        payload = {"author": "test-bot", "body": "Part of #1",
                   "created_at": "2026-12-25T22:33:00Z", "is_pr": False,
                   "state": "open"}
        with patch.object(client, "_run", return_value=(0, __import__("json").dumps(payload), "")) as run:
            meta = client.item_meta(REPO, 513)
        self.assertEqual(meta["author"], "test-bot")
        self.assertEqual(meta["body"], "Part of #1")
        self.assertEqual(meta["created_at"], "2026-12-25T22:33:00Z")
        self.assertFalse(meta["is_pr"])
        self.assertIn(f"repos/{REPO}/issues/513", run.call_args[0][0])
        with patch.object(client, "_run", return_value=(1, "", "HTTP 404")):
            self.assertIsNone(client.item_meta(REPO, 513))


class SlicePartOfRefusalTests(unittest.IsolatedAsyncioTestCase):
    async def test_slice_with_part_of_approved_parent_links_right_after_filing(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel, client, _group, sent = await make_env(
                tmp, peers={"DeepSeek": "DeepSeekBot"})
            from swarmly.state import approvals as approvals_mod
            await approvals_mod.record_approval(
                channel.state_link.store, REPO, 600, by="admin:1", source="card")
            client.add(REPO, 600, author="test-bot", body="Tracking")
            client.add(REPO, 601, author="test-bot", body="Part of #600")
            channel.state_link.note_reply(
                GROUP, TOPIC,
                "LINK: #601 as work\nASSIGN: @DeepSeek #601 as developer")
            await drain(channel)
            self.assertIn(f"https://github.com/{REPO}/issues/601", _refs(channel))
            self.assertFalse(
                any("Registry refused" in text for text, _kw in sent), sent)

    async def test_slice_with_tracked_in_is_refused_and_names_missing_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel, client, _group, sent = await make_env(
                tmp, peers={"DeepSeek": "DeepSeekBot"})
            from swarmly.state import approvals as approvals_mod
            await approvals_mod.record_approval(
                channel.state_link.store, REPO, 600, by="admin:1", source="card")
            client.add(REPO, 600, author="test-bot", body="Tracking")
            for num in (601, 602, 603):
                client.add(REPO, num, author="test-bot",
                           body=f"Slice {num - 600} of #599, tracked in #600")
            channel.state_link.note_reply(
                GROUP, TOPIC,
                "LINK: #601 as work\nLINK: #602 as work\nLINK: #603 as work\n"
                "ASSIGN: @DeepSeek #601 as developer\n"
                "ASSIGN: @DeepSeek #602 as developer\nPHASE: #601 development")
            await drain(channel)
            self.assertEqual(_refs(channel), [])
            self.assertEqual(len(channel._own_briefs), 1, channel._own_briefs)
            self.assertIn("Part of #<tracking>", channel._own_briefs[0])
            refusal_notices = [text for text, _kw in sent if "Registry refused" in text]
            self.assertEqual(len(refusal_notices), 1, refusal_notices)
            self.assertEqual(len(refusal_notices[0].splitlines()), 1, refusal_notices[0])
            self.assertIn("6 lines", refusal_notices[0])
            self.assertIn("Part of #<tracking>", refusal_notices[0])

    async def test_child_of_unapproved_parent_is_refused_with_parent_reason(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel, client, _group, sent = await make_env(
                tmp, peers={"DeepSeek": "DeepSeekBot"})
            client.add(REPO, 600, author="test-bot", body="Tracking")
            client.add(REPO, 601, author="test-bot", body="Part of #600")
            channel.state_link.note_reply(GROUP, TOPIC, "LINK: #601 as work")
            await drain(channel)
            self.assertEqual(_refs(channel), [])
            self.assertEqual(len(channel._own_briefs), 1, channel._own_briefs)
            self.assertIn("parent #600 is not approved by the admin",
                          channel._own_briefs[0])
            refusal_notices = [text for text, _kw in sent if "Registry refused" in text]
            self.assertEqual(len(refusal_notices), 1, refusal_notices)
            self.assertIn("parent #600 is not approved by the admin",
                          refusal_notices[0])

    async def test_child_of_closed_approved_parent_is_refused_as_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel, client, _group, sent = await make_env(
                tmp, peers={"DeepSeek": "DeepSeekBot"})
            from swarmly.state import approvals as approvals_mod
            await approvals_mod.record_approval(
                channel.state_link.store, REPO, 600, by="admin:1", source="card")
            client.add(REPO, 600, author="test-bot", body="Tracking", state="closed")
            client.add(REPO, 601, author="test-bot", body="Part of #600")
            channel.state_link.note_reply(GROUP, TOPIC, "LINK: #601 as work")
            await drain(channel)
            self.assertEqual(_refs(channel), [])
            self.assertFalse(
                approvals_mod.is_approved(channel.state_link.store, REPO, 601))
            self.assertEqual(len(channel._own_briefs), 1, channel._own_briefs)
            self.assertIn("parent #600 is closed", channel._own_briefs[0])
            refusal_notices = [text for text, _kw in sent if "Registry refused" in text]
            self.assertEqual(len(refusal_notices), 1, refusal_notices)
            self.assertIn("parent #600 is closed", refusal_notices[0])

    async def test_child_of_unreadable_parent_falls_back_to_open(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel, client, _group, sent = await make_env(
                tmp, peers={"DeepSeek": "DeepSeekBot"})
            from swarmly.state import approvals as approvals_mod
            await approvals_mod.record_approval(
                channel.state_link.store, REPO, 600, by="admin:1", source="card")
            client.add(REPO, 601, author="test-bot", body="Part of #600")
            channel.state_link.note_reply(GROUP, TOPIC, "LINK: #601 as work")
            await drain(channel)
            self.assertIn(f"https://github.com/{REPO}/issues/601", _refs(channel))
            self.assertTrue(
                approvals_mod.is_approved(channel.state_link.store, REPO, 601))
            self.assertFalse(
                any("Registry refused" in text for text, _kw in sent), sent)

    async def test_titled_and_mixed_ref_links_group_into_one_admin_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel, client, _group, sent = await make_env(
                tmp, peers={"DeepSeek": "DeepSeekBot"})
            client.add(REPO, 601, author="test-bot", body="Slice one")
            channel.state_link.note_reply(
                GROUP, TOPIC,
                f"LINK: #601 as work — Slice one\nASSIGN: @DeepSeek {REPO}#601 as developer")
            await drain(channel)
            self.assertEqual(_refs(channel), [])
            refusal_notices = [text for text, _kw in sent if "Registry refused" in text]
            self.assertEqual(len(refusal_notices), 1, refusal_notices)
            self.assertEqual(len(refusal_notices[0].splitlines()), 1, refusal_notices[0])
            self.assertIn("2 lines", refusal_notices[0])

    async def test_watcher_and_channel_pr_inheritance_refuse_closed_parent(self):
        from swarmly.github.watch import GitHubWatcher
        from swarmly.state import approvals as approvals_mod
        with tempfile.TemporaryDirectory() as tmp:
            channel, client, _group, _sent = await make_env(
                tmp, peers={"DeepSeek": "DeepSeekBot"})
            await approvals_mod.record_approval(
                channel.state_link.store, REPO, 600, by="admin:1", source="card")
            client.add(REPO, 600, author="test-bot", body="Tracking", state="closed")
            client.add(REPO, 601, author="test-bot", body="Part of #600", is_pr=True)
            proj = channel.config.projects["app"]
            watcher = GitHubWatcher(
                channel.config, client=client,
                state_path=Path(tmp) / "poll.json", channel=channel)
            self.assertFalse(await watcher._record_inherited_approval(
                proj, {"number": 601, "author": {"login": "test-bot"},
                       "body": "Part of #600"}))
            self.assertFalse(await channel._pr_inherits_issue_approval(
                channel.state_link.store, REPO, 601, GROUP, TOPIC))


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
