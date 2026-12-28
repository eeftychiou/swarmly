"""Acceptance tests for #970 (#967 slice 1): admin approval store and transport refusal.

These tests exercise the public transport paths only (RegistryOps/StateLink/channel/watcher)
so the red step fails on behaviour, never on an import.
"""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from swarmly.github.watch import GitHubWatcher
from swarmly.state import keys as K
from swarmly.state.records import Link, Topic, now_iso
from swarmly.state.store import MemoryLog, MemoryStore
from swarmly.telegram.adapters.base import AdapterReply
from tests.aio import run
from tests.test_github_watch import make_test_config
from tests.test_home_monitoring_pr_routing import _seed_topic, _work_link
from tests.test_state_store import Clock as StoreClock, FakeGroup
from tests.test_swarm_projects import _make_store_channel
from tests.test_telegram_channel import ADMIN_ID, GROUP, event

REPO = "o/r"
TOPIC = 55


def _small_channel(tmp: str, *, alias: str = "Claudebot",
                   bot_name: str = "Claude_obot", group=None, peers=None):
    if group is None:
        group = FakeGroup(StoreClock())
    (Path(tmp) / "app").mkdir(parents=True, exist_ok=True)
    channel = _make_store_channel(
        tmp_dir=Path(tmp),
        alias=alias,
        bot_name=bot_name,
        role="coordinator",
        group=group,
        peers=peers,
        projects={
            "app": {
                "repo": REPO,
                "topics": [TOPIC],
                "members": {alias: {"roles": ["coordinator"]}},
            },
        },
        workspace={"root": tmp},
        fake_add_clone=False,
    )
    channel.topics.remember(GROUP, TOPIC, "round")
    return channel


def _admin(text: str, thread_id: int = TOPIC, **kw):
    return event(text, author_id=ADMIN_ID, username="admin", is_bot=False,
                 thread_id=thread_id, **kw)


class ApprovalEnforcementTests(unittest.TestCase):
    def _link(self):
        from tests.test_registry_links import LinkFlowTests
        return LinkFlowTests().link()

    @staticmethod
    def _record(link):
        link.channel.sent = []
        link.channel.briefs = []

        async def send(text, **kwargs):
            link.channel.sent.append((text, kwargs))

        link.channel.send = send
        link.channel._run_own_task = (
            lambda text, chat, thread, name: link.channel.briefs.append(text))

    @staticmethod
    async def _drain(link):
        tasks = list(getattr(link, "_tasks", ()))
        if tasks:
            await asyncio.gather(*tasks)

    def test_unapproved_link_assign_and_phase_are_refused_with_a_reason(self):
        link = self._link()
        self._record(link)

        async def go():
            link.note_reply(
                -100, TOPIC,
                "LINK: #971 as work\nLINK: #972 as tracking\n"
                "ASSIGN: @DeepSeek #971 as developer\nPHASE: #971 review")
            await self._drain(link)

        asyncio.run(go())
        data = link.store.read(K.topic(TOPIC)) or {}
        self.assertEqual(data.get("links") or [], [],
                         "an unapproved item was linked or changed")
        notice = "\n".join(text for text, _ in link.channel.sent)
        self.assertIn("Registry refused", notice)
        self.assertIn("not approved", notice.lower())

    def test_assign_and_phase_on_linked_unapproved_work_are_refused(self):
        link = self._link()
        self._record(link)
        stamp = now_iso(link.clock)
        closed = Topic(
            topic_id=TOPIC, chat_id=-100, title="old closed", status="open",
            opened_by="admin", opened_at=stamp, last_activity=stamp,
            links=[Link(
                id="L1", provider="github", kind="issue",
                ref=f"https://github.com/{REPO}/issues/12", role="work",
                title="#12", status="closed", phase="done", phase_at=stamp,
                added_by="legacy", added_at=stamp, updated_by="legacy", updated_at=stamp,
            )],
        )

        async def go():
            await link.store.write(K.topic(TOPIC), closed.to_dict())
            await link.store.refresh()
            link.note_reply(
                -100, TOPIC,
                "ASSIGN: @DeepSeek #12 as developer\nPHASE: #12 development")
            await self._drain(link)

        asyncio.run(go())
        topic = Topic.from_dict(link.store.read(K.topic(TOPIC)))
        old_link = topic.link("L1")
        self.assertEqual(old_link.assignees, [])
        self.assertEqual(old_link.phase, "done")
        notice = "\n".join(text for text, _ in link.channel.sent)
        self.assertIn("not approved", notice.lower())

    def test_an_admin_message_naming_the_item_approves_it_for_linking(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel = _small_channel(tmp, peers={"Codex": "CodexBot"})

            async def go():
                await channel.state_link.store.start()
                await channel.state_link.store.claim_lease(10 ** 6)
                await channel.handle_event(_admin("Please work on #970"))

                async def reply():
                    channel.state_link.note_reply(
                        GROUP, TOPIC,
                        "LINK: #970 as work\nLINK: #971 as work\nLINK: #972 as work")
                    await self._drain(channel.state_link)

                await reply()

            run(go())
            data = channel.state_link.store.read(K.topic(TOPIC)) or {}
            refs = [link.get("ref") for link in data.get("links") or []]
            self.assertTrue(any(ref and ref.endswith("/issues/970") for ref in refs),
                            f"admin-approved #970 was not linked: {refs}")
            self.assertFalse(any(ref and ref.endswith("/issues/971") for ref in refs), refs)
            self.assertFalse(any(ref and ref.endswith("/issues/972") for ref in refs), refs)

    def test_peer_bot_and_own_brief_text_does_not_approve(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel = _small_channel(tmp, peers={"Codex": "CodexBot"})
            sent = []
            channel.send = lambda text, **kw: sent.append(text) or _ok_send()
            channel._run_own_task = lambda *a, **k: None

            async def go():
                await channel.state_link.store.start()
                await channel.state_link.store.claim_lease(10 ** 6)
                # peer bot: same text as the admin's approval message
                await channel.handle_event(event(
                    "Please work on #971", author_id=202, username="CodexBot",
                    is_bot=True, thread_id=TOPIC))
                # own brief: same text, even with the admin's user id
                own = _admin("Please work on #972")
                own.self_task = True
                await channel.handle_event(own)

                async def reply():
                    channel.state_link.note_reply(
                        GROUP, TOPIC,
                        "LINK: #971 as work\nLINK: #972 as work")
                    await self._drain(channel.state_link)

                await reply()

            run(go())
            data = channel.state_link.store.read(K.topic(TOPIC)) or {}
            refs = [link.get("ref") for link in data.get("links") or []]
            self.assertEqual(refs, [], f"peer/own-brief text approved items: {refs}")
            self.assertTrue(any("not approved" in str(text).lower() for text in sent),
                            sent)

    def test_a_github_comment_turn_does_not_approve(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel = _small_channel(tmp)
            channel.send = lambda text, **kw: _ok_send()
            channel._run_own_task = lambda *a, **k: None
            adapter = _ReplyAdapter("LINK: o/r#973 as work")
            channel._adapter_for = lambda chat, thread: adapter
            channel.project_auto_pause_reason = lambda key, now=None: ""
            sent = []
            channel.send = lambda text, **kw: sent.append(text) or _ok_send()

            async def go():
                await channel.state_link.store.start()
                await channel.state_link.store.claim_lease(10 ** 6)
                # A GitHub comment is a transport wake (own brief); its text must never
                # approve even when it says the same words an admin message would.
                wake = event("Please work on #973\n\n\u2014 GitHub comment",
                             author_id=ADMIN_ID, username="admin", is_bot=False,
                             thread_id=TOPIC)
                wake.self_task = True
                await channel.handle_event(wake)
                await self._drain(channel.state_link)

            run(go())
            data = channel.state_link.store.read(K.topic(TOPIC)) or {}
            self.assertEqual(data.get("links") or [], [])
            self.assertTrue(any("not approved" in str(t).lower() for t in sent), sent)

    def test_open_work_linked_before_upgrade_counts_as_approved(self):
        link = self._link()
        self._record(link)
        stamp = now_iso(link.clock)
        old = Topic(
            topic_id=TOPIC, chat_id=-100, title="old round", status="open",
            opened_by="admin", opened_at=stamp, last_activity=stamp,
            links=[Link(
                id="L1", provider="github", kind="issue",
                ref=f"https://github.com/{REPO}/issues/12", role="work",
                title="#12", status="open", phase="development",
                phase_at=stamp, added_by="legacy", added_at=stamp,
                updated_by="legacy", updated_at=stamp,
            )],
        )

        async def go():
            await link.store.write(K.topic(TOPIC), old.to_dict())
            await link.store.refresh()
            link.note_reply(
                -100, TOPIC,
                "ASSIGN: @DeepSeek #12 as developer\nPHASE: #12 review\n"
                "LINK: #13 as work")
            await self._drain(link)

        asyncio.run(go())
        topic = Topic.from_dict(link.store.read(K.topic(TOPIC)))
        old_link = topic.link("L1")
        self.assertEqual(old_link.phase, "review")
        self.assertEqual([(a.agent, a.role) for a in old_link.assignees],
                         [("DeepSeek", "developer")])
        self.assertFalse(any(l.title == "#13" for l in topic.links),
                         "a new unapproved #13 was linked")

    def test_tracking_close_does_not_rehome_unapproved_items_as_approved_work(self):
        link = self._link()
        self._record(link)
        stamp = now_iso(link.clock)
        topic = Topic(
            topic_id=TOPIC, chat_id=-100, title="round", status="open",
            opened_by="admin", opened_at=stamp, last_activity=stamp,
            links=[Link(
                id="L1", provider="github", kind="issue",
                ref=f"https://github.com/{REPO}/issues/34", role="tracking",
                title="#34", added_by="admin", added_at=stamp,
                updated_by="admin", updated_at=stamp,
            )],
        )
        from swarmly.state import approvals as approvals_mod

        async def go():
            await link.store.write(K.topic(TOPIC), topic.to_dict())
            await link.store.refresh()
            await link.approve_item(REPO, 43, by="admin:1")
            closed = await link.record_close_decision(
                TOPIC, REPO, 34, items=[42, 43], by="transport", closed_at=stamp)
            link.note_reply(
                -100, TOPIC,
                "ASSIGN: @DeepSeek #42 as developer\nPHASE: #42 development")
            await self._drain(link)
            return closed

        closed = asyncio.run(go())
        self.assertTrue(closed)
        record = Topic.from_dict(link.store.read(K.topic(TOPIC)))
        work_refs = [item.ref for item in record.links if item.role == "work"]
        self.assertIn("https://github.com/o/r/issues/43", work_refs)
        self.assertNotIn("https://github.com/o/r/issues/42", work_refs)
        self.assertFalse(approvals_mod.is_approved(link.store, REPO, 42))
        notice = "\n".join(text for text, _ in link.channel.sent)
        self.assertIn("#42", notice)
        self.assertIn("refused", notice.lower())

    def test_approval_survives_restart_and_coordinator_handover(self):
        with tempfile.TemporaryDirectory() as tmp:
            clock = StoreClock()
            group = FakeGroup(clock)
            shared = MemoryLog(clock=clock)
            first = _small_channel(tmp, group=group)
            first.state_link.store = MemoryStore("Claudebot", shared, clock=clock)

            async def seed():
                await first.state_link.store.start()
                await first.state_link.store.claim_lease(10 ** 6)
                await first.handle_event(_admin("Please work on #970"))
                await first.state_link.store.release_lease()

            run(seed())

            second = _small_channel(tmp, alias="DeepSeek", bot_name="DeepSeek_bot",
                                    group=group)
            second.state_link.store = MemoryStore("DeepSeek", shared, clock=clock)
            second.topics.remember(GROUP, TOPIC, "round")
            sent = []
            second.send = lambda text, **kw: sent.append(text) or _ok_send()
            second._run_own_task = lambda *a, **k: None

            async def handover():
                await second.state_link.store.start()
                await second.state_link.store.claim_lease(10 ** 6)
                # the new coordinator (a fresh process reading the shared store) links
                # the approved item and is refused for a never-approved one.
                second.state_link.note_reply(
                    GROUP, TOPIC,
                    "LINK: #970 as work\nLINK: #971 as work")
                await self._drain(second.state_link)

            run(handover())
            data = second.state_link.store.read(K.topic(TOPIC)) or {}
            refs = [l.get("ref") for l in data.get("links") or []]
            self.assertTrue(any(ref and ref.endswith("/issues/970") for ref in refs), refs)
            self.assertFalse(any(ref and ref.endswith("/issues/971") for ref in refs), refs)
            self.assertTrue(any("not approved" in str(t).lower() for t in sent), sent)


    def test_approvals_from_two_bots_converge_under_the_store_cas(self):
        from swarmly.state import approvals as approvals_mod
        clock = StoreClock()
        shared = MemoryLog(clock=clock)
        a = MemoryStore("Claudebot", shared, clock=clock)
        b = MemoryStore("DeepSeek", shared, clock=clock)

        async def go():
            await a.start()
            await b.start()
            results = await asyncio.gather(
                approvals_mod.record_approval(a, "o/r", 970, by="admin:1"),
                approvals_mod.record_approval(b, "o/r", 970, by="admin:1"))
            await a.refresh()
            await b.refresh()
            return (list(results), approvals_mod.is_approved(a, "o/r", 970),
                    approvals_mod.is_approved(b, "o/r", 970))

        results, a_ok, b_ok = asyncio.run(go())
        self.assertEqual(results, [True, True])
        self.assertTrue(a_ok and b_ok)


class OwnIssueSignatureTests(unittest.TestCase):
    def test_alias_signed_body_opened_by_another_account_is_not_own(self):
        with tempfile.TemporaryDirectory() as tmp:
            from tests.test_monitoring import watch_config
            cfg = watch_config(Path(tmp))
            watcher = GitHubWatcher(cfg, client=SimpleNamespace(),
                                    state_path=Path(tmp) / "gh.json", channel=None)
            project = SimpleNamespace(key="app", repo="org/app")
            forged = {
                "number": 970, "title": "Looks official",
                "body": "Fix the thing.\n\n\u2014 Hermes",
                "author": {"login": "stranger"},
            }
            self.assertFalse(watcher._own_issue(project, forged))
            own = {
                "number": 971, "title": "Raised by the swarm",
                "body": "Part of #1",
                "author": {"login": "test-bot"},
            }
            self.assertTrue(watcher._own_issue(project, own))
            # A Telegram alias/handle is not a configured GitHub login.
            alias_login = {
                "number": 972, "title": "Alias login", "body": "Part of #1",
                "author": {"login": "Hermes"},
            }
            self.assertFalse(watcher._own_issue(project, alias_login))
            self.assertFalse(watcher._is_swarm_pr_author(
                {"number": 973, "body": "", "author": {"login": "Hermes"}}))
            self.assertTrue(watcher._is_swarm_pr_author(
                {"number": 974, "body": "", "author": {"login": "test-bot"}}))


class InheritanceTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_swarm_item_inherits_only_from_an_approved_parent(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel = _small_channel(
                tmp,
                group=FakeGroup(StoreClock()),
            )
            channel.state_link.store.CONFIRM_SECONDS = 0.0
            await channel.state_link.store.start()
            await channel.state_link.store.claim_lease(10 ** 6)
            channel.config.github = _github_cfg()
            channel.is_coordinator = lambda **_kw: True
            stamp = now_iso()
            parent = Topic(
                topic_id=TOPIC, chat_id=GROUP, title="round", status="open",
                opened_by="admin", opened_at=stamp, last_activity=stamp,
                links=[Link(
                    id="L1", provider="github", kind="issue",
                    ref=f"https://github.com/{REPO}/issues/12", role="work",
                    title="#12", status="open", phase="development",
                    phase_at=stamp, added_by="legacy", added_at=stamp,
                    updated_by="legacy", updated_at=stamp,
                )],
            )
            await channel.state_link.store.write(K.topic(TOPIC), parent.to_dict())
            await channel.state_link.store.refresh()
            sent = []
            channel.send = lambda text, **kw: sent.append(text) or _ok_send()
            channel._run_own_task = lambda *a, **k: None

            class Client:
                def __init__(self):
                    self.issues = []
                    self.prs = []

                def outside_voices(self, repo, number):
                    return {"author": "", "comments": [], "body": ""}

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

            client = Client()
            watcher = GitHubWatcher(channel.config, client=client,
                                    state_path=Path(tmp) / "poll.json",
                                    channel=channel)
            watcher._may_poll = lambda: True

            async def delivered(*_a, **_k):
                return AdapterReply(text="ok", ok=True)

            watcher._deliver = delivered
            await watcher.poll_once()                 # baseline: empty

            client.issues = [
                {"number": 20, "title": "approved child",
                 "body": "Part of #12\n\n\u2014 Claudebot",
                 "author": {"login": "efty-swarm-bot"},
                 "url": f"https://github.com/{REPO}/issues/20"},
                {"number": 21, "title": "unapproved child",
                 "body": "Part of #13\n\n\u2014 Claudebot",
                 "author": {"login": "efty-swarm-bot"},
                 "url": f"https://github.com/{REPO}/issues/21"},
                {"number": 22, "title": "alias login is not a swarm login",
                 "body": "Part of #12",
                 "author": {"login": "Claudebot"},
                 "url": f"https://github.com/{REPO}/issues/22"},
            ]
            await watcher.poll_once()
            client.prs = [{
                "number": 30, "title": "branch fallback only", "body": "",
                "headRefName": "deepseek/12-evil", "headRefOid": "aaa1111",
                "author": {"login": "efty-swarm-bot"},
                "url": f"https://github.com/{REPO}/pull/30",
            }]
            await watcher.poll_once()

            channel.state_link.note_reply(
                GROUP, TOPIC,
                "LINK: o/r#20 as work\nLINK: o/r#21 as work\n"
                "LINK: o/r#22 as work\nLINK: o/r#30 as work")
            tasks = list(getattr(channel.state_link, "_tasks", ()))
            if tasks:
                await asyncio.gather(*tasks)
            data = channel.state_link.store.read(K.topic(TOPIC)) or {}
            refs = [link.get("ref") for link in data.get("links") or []]
            self.assertTrue(any(ref and ref.endswith("/issues/20") for ref in refs),
                            f"approved child #20 did not inherit: {refs}")
            for number in (21, 22, 30):
                self.assertFalse(
                    any(ref and ref.endswith(f"/{number}") and
                        ("/issues/" + str(number) in ref or "/pull/" + str(number) in ref)
                        for ref in refs),
                    f"# {number} was linked without approval: {refs}")
            from swarmly.state import approvals as approvals_mod
            for number in (21, 22, 30):
                self.assertFalse(
                    approvals_mod.is_approved(channel.state_link.store, REPO, number))
            self.assertTrue(any("not approved" in str(t).lower() for t in sent), sent)




class ApprovalParsingTests(unittest.TestCase):
    def test_the_store_key_is_per_repo_and_number_and_anyone_may_write(self):
        key = K.approval("O/R", 970)
        self.assertEqual(key, "approval/o/r#970")
        self.assertEqual(K.approval_of(key), ("o/r", 970))
        self.assertEqual(K.owner(key), K.ANYONE)
        self.assertTrue(K.valid(key))
        self.assertFalse(K.valid("approval/no-repo#1"))

    def test_malformed_or_denied_records_do_not_approve(self):
        from swarmly.state import approvals as approvals_mod
        clock = StoreClock()
        store = MemoryStore("Claudebot", MemoryLog(clock=clock), clock=clock)
        stamp = now_iso(clock)
        open_work = Topic(
            topic_id=TOPIC, chat_id=-100, title="old", status="open",
            opened_by="admin", opened_at=stamp, last_activity=stamp,
            links=[Link(
                id="L1", provider="github", kind="issue",
                ref=f"https://github.com/{REPO}/issues/12", role="work",
                title="#12", status="open", phase="development", phase_at=stamp,
                added_by="legacy", added_at=stamp, updated_by="legacy",
                updated_at=stamp,
            )],
        )

        async def go():
            await store.start()
            await store.claim_lease(10 ** 6)
            await store.write(K.topic(TOPIC), open_work.to_dict())
            await store.write(K.approval(REPO, 12), {})
            await store.write(K.approval(REPO, 13), False)
            await store.write(K.approval(REPO, 14), True)
            await store.refresh()
            return tuple(approvals_mod.is_approved(store, REPO, number)
                         for number in (12, 13, 14))

        self.assertEqual(asyncio.run(go()), (False, False, False))

    def test_admin_message_refs_are_parsed_and_topic_ids_are_not_issues(self):
        from swarmly.state import approvals as approvals_mod
        text = ("Please work on #970 and https://github.com/O/R/pull/971, "
                "x/y#972, issue 973; work on 967; ignore topic #55 and tg-974.")
        self.assertEqual(approvals_mod.parse_item_refs(
            text, default_repo="o/r", topic_ids=[55]),
            [("o/r", 970), ("O/R", 971), ("x/y", 972), ("o/r", 973),
             ("o/r", 967)])
        self.assertEqual(approvals_mod.parse_item_refs("#970"), [])
        self.assertEqual(approvals_mod.parse_item_refs("nothing here"), [])
        self.assertEqual(approvals_mod.parent_refs("Part of #12\nCloses #13"), [12, 13])


def _github_cfg():
    from swarmly.telegram.config import GitHubSettings

    return GitHubSettings(login="efty-swarm-bot", logins=["efty-swarm-bot"],
                          poll_minutes=5)


def _ok_send():
    async def done(*_a, **_k):
        return SimpleNamespace(message_id=1)
    return done()


class _ReplyAdapter:
    def __init__(self, text):
        self.text = text

    def transcript_roots(self):
        return []

    async def respond(self, message):
        return AdapterReply(text=self.text)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
