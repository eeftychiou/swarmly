"""Tests for #894: home-topic monitoring PR routing and duplicate LINK refusal."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from swarmly.github.client import GitHubClient
from swarmly.github.watch import GitHubWatcher
from swarmly.state import keys as K
from swarmly.state.records import Link, Topic, now_iso
from swarmly.telegram.adapters.base import AdapterReply
from swarmly.telegram.projects import ProjectRouter
from tests.aio import run
from tests.test_state_store import Clock as StoreClock, FakeGroup
from tests.test_swarm_projects import _make_store_channel
from tests.test_telegram_channel import GROUP, make_config


class _FakeClient:
    def __init__(self, *, issues=None, prs=None, item_states=None):
        self.issues = list(issues or [])
        self.prs = list(prs or [])
        self.item_states = dict(item_states or {})

    def notifications(self, repo=None):
        return []

    def open_issues(self, repo, limit=100):
        return list(self.issues)

    def outside_voices(self, repo, number):
        return {"author": "", "comments": [], "body": ""}

    def open_prs(self, repo, limit=30):
        return list(self.prs)

    def open_pr_checks(self, repo, limit=30):
        return []

    def issue_comments(self, repo, number, since=None):
        return []

    def ref_kind_state(self, repo, number):
        return self.item_states.get((repo, int(number)))

    def issues_with_label(self, repo, label, state="all"):
        return []

    def pr_view(self, repo, number):
        return None


def _seed_topic(store, thread_id: int, links: list[Link]):
    stamp = now_iso()
    topic = Topic(
        topic_id=thread_id,
        chat_id=GROUP,
        title=f"topic-{thread_id}",
        status="open",
        opened_by="admin",
        opened_at=stamp,
        last_activity=stamp,
        links=links,
    )
    run(store.write(K.topic(thread_id), topic.to_dict()))


def _work_link(link_id: str, ref: str, *, status: str = "open") -> Link:
    stamp = now_iso()
    return Link(
        id=link_id,
        provider="github",
        kind="issue",
        ref=ref,
        role="work",
        title=f"#{ref.rsplit('/', 1)[-1]}",
        status=status,
        phase="done" if status == "closed" else "development",
        phase_at=stamp,
        added_by="Claudebot",
        added_at=stamp,
        updated_by="Claudebot",
        updated_at=stamp,
    )


class TestHomeMonitoringPrRouting(unittest.TestCase):
    def _setup_watcher(self, tmp: Path, ws: Path, client: _FakeClient):
        channel = _make_store_channel(
            tmp_dir=tmp,
            alias="Claudebot",
            bot_name="Claude_obot",
            role="coordinator",
            group=FakeGroup(StoreClock()),
            workspace={"root": str(ws)},
            fake_add_clone=False,
        )
        run(channel.state_link.store.start())
        run(channel.state_link.store.claim_lease(10 ** 6))
        channel.is_coordinator = lambda **_kw: True

        # Configure swarmly project with home_topic=160622 and github login.
        cfg = make_config(
            agent={"alias": "Claudebot", "name": "Claude_obot", "role": "coordinator"},
            github={"poll_minutes": 5, "login": "efty-swarm-bot",
                    "logins": ["efty-swarm-bot"]},
            projects={
                "swarmly": {
                    "repo": "eeftychiou/swarmly",
                    "topics": [160599, 160622],
                    "members": {"Claudebot": {"roles": ["coordinator"]}},
                },
            },
            peers={"Antigravity": "@agy_dd_bot"},
        )
        cfg.projects["swarmly"].home_topic = 160622
        channel.config.github = cfg.github
        channel.config.projects = cfg.projects
        channel.router = ProjectRouter(list(cfg.projects.values()), GROUP)

        delivered = []
        sent_msgs = []
        orig_send = channel.send

        async def rec_send(text, **kwargs):
            sent_msgs.append((kwargs.get("thread_id"), text))
            return await orig_send(text, **kwargs)

        channel.send = rec_send
        channel._recorded_sends = sent_msgs

        async def fake_deliver(project, incoming, chat_id, thread_id, router):
            delivered.append((thread_id, incoming.text))
            return AdapterReply(ok=True, text="ok")

        watcher = GitHubWatcher(
            cfg,
            client=client,
            state_path=tmp / "poll_state.json",
            channel=channel,
        )
        watcher._deliver = fake_deliver
        watcher._may_poll = lambda: True

        async def _no_resolve(*_args, **_kwargs):
            return None

        channel.resolve_topic_folder = _no_resolve
        return channel, watcher, delivered

    def test_bot_pr_closing_linked_issue_routes_to_issue_topic_not_home(self):
        with tempfile.TemporaryDirectory() as d1, tempfile.TemporaryDirectory() as ws:
            client = _FakeClient()
            channel, watcher, delivered = self._setup_watcher(Path(d1), Path(ws), client)
            _seed_topic(
                channel.state_link.store,
                160599,
                [_work_link("L1", "https://github.com/eeftychiou/swarmly/issues/884")],
            )
            # Baseline poll.
            run(watcher.poll_once())
            self.assertEqual(delivered, [])

            # Bot opens PR #892 closing #884.
            client.prs = [{
                "number": 892,
                "title": "fix: refuse development work in unbound topics",
                "body": "Closes #884\n\n— DeepSeek",
                "headRefName": "deepseek/884-unbound-topic-dev-gate",
                "headRefOid": "f498041",
                "author": {"login": "efty-swarm-bot"},
                "url": "https://github.com/eeftychiou/swarmly/pull/892",
            }]
            outcome = run(watcher.poll_once())
            self.assertEqual(outcome.monitor_wakes, 0)
            self.assertEqual(delivered, [])

            # PR #892 is now linked in topic 160599, and topic 160599 was notified.
            topic_a = channel.state_link.store.read(K.topic(160599)) or {}
            refs = [link.get("ref") for link in topic_a.get("links") or []]
            self.assertIn("https://github.com/eeftychiou/swarmly/pull/892", refs)
            sent_a = [t for tid, t in channel._recorded_sends if tid == 160599]
            self.assertTrue(any("892" in t and "884" in t for t in sent_a), sent_a)

    def test_part_of_and_branch_fallback_route_pr_to_issue_topic(self):
        with tempfile.TemporaryDirectory() as d1, tempfile.TemporaryDirectory() as ws:
            client = _FakeClient()
            channel, watcher, delivered = self._setup_watcher(Path(d1), Path(ws), client)
            _seed_topic(
                channel.state_link.store,
                160599,
                [_work_link("L1", "https://github.com/eeftychiou/swarmly/issues/885")],
            )
            client.item_states[("eeftychiou/swarmly", 885)] = ("open", False)
            run(watcher.poll_once())
            # #896 is on the branch fallback, which is only routing: it needs its own
            # approval (or a Part of/Closes parent ref) to auto-link.
            run(channel.state_link.approve_item(
                "eeftychiou/swarmly", 896, by="admin:1"))

            client.prs = [
                {
                    "number": 895,
                    "title": "slice 1",
                    "body": "Part of #885",
                    "headRefName": "misc-branch",
                    "headRefOid": "aaa1111",
                    "author": {"login": "efty-swarm-bot"},
                    "url": "https://github.com/eeftychiou/swarmly/pull/895",
                },
                {
                    "number": 896,
                    "title": "slice 2",
                    "body": "",
                    "headRefName": "fix/885-coordinator-freeze",
                    "headRefOid": "bbb2222",
                    "author": {"login": "efty-swarm-bot"},
                    "url": "https://github.com/eeftychiou/swarmly/pull/896",
                },
            ]
            outcome = run(watcher.poll_once())
            self.assertEqual(outcome.monitor_wakes, 0)
            self.assertEqual(delivered, [])
            topic_a = channel.state_link.store.read(K.topic(160599)) or {}
            refs = [link.get("ref") for link in topic_a.get("links") or []]
            self.assertIn("https://github.com/eeftychiou/swarmly/pull/895", refs)
            self.assertIn("https://github.com/eeftychiou/swarmly/pull/896", refs)

    def test_branch_fallback_with_empty_body_does_not_inherit_approval(self):
        with tempfile.TemporaryDirectory() as d1, tempfile.TemporaryDirectory() as ws:
            client = _FakeClient()
            channel, watcher, delivered = self._setup_watcher(Path(d1), Path(ws), client)
            _seed_topic(
                channel.state_link.store,
                160599,
                [_work_link("L1", "https://github.com/eeftychiou/swarmly/issues/885")],
            )
            run(watcher.poll_once())

            client.prs = [{
                "number": 897,
                "title": "branch fallback only",
                "body": "",
                "headRefName": "deepseek/885-evil",
                "headRefOid": "bbb2223",
                "author": {"login": "efty-swarm-bot"},
                "url": "https://github.com/eeftychiou/swarmly/pull/897",
            }]
            run(watcher.poll_once())
            from swarmly.state import approvals as approvals_mod
            self.assertFalse(approvals_mod.is_approved(
                channel.state_link.store, "eeftychiou/swarmly", 897))
            topic_a = channel.state_link.store.read(K.topic(160599)) or {}
            refs = [link.get("ref") for link in topic_a.get("links") or []]
            self.assertNotIn("https://github.com/eeftychiou/swarmly/pull/897", refs)
            self.assertEqual(delivered, [])
            cards = [c for c in channel._topic_cards.values() if c.kind == "approval"]
            self.assertTrue(any("#897" in " ".join(c.items) for c in cards), cards)

    def test_admin_pr_with_no_refs_posts_a_card_in_the_home_topic(self):
        with tempfile.TemporaryDirectory() as d1, tempfile.TemporaryDirectory() as ws:
            client = _FakeClient()
            channel, watcher, delivered = self._setup_watcher(Path(d1), Path(ws), client)
            run(watcher.poll_once())

            client.prs = [{
                "number": 900,
                "title": "docs: update README",
                "body": "Small typo fix.",
                "headRefName": "patch-1",
                "headRefOid": "ccc3333",
                "author": {"login": "DasIcht"},
                "authorAssociation": "OWNER",
                "url": "https://github.com/eeftychiou/swarmly/pull/900",
            }]
            outcome = run(watcher.poll_once())
            self.assertEqual(outcome.monitor_wakes, 0)
            self.assertEqual(delivered, [])
            cards = [c for c in channel._topic_cards.values() if c.kind == "approval"]
            self.assertEqual(len(cards), 1, cards)
            self.assertIn("#900", " ".join(cards[0].items))
            self.assertEqual((cards[0].chat_id, cards[0].thread_id),
                             (channel.config.identity.home_channel_id, 160622))

    def test_bot_pr_without_approved_parent_needs_the_card_not_a_turn(self):
        with tempfile.TemporaryDirectory() as d1, tempfile.TemporaryDirectory() as ws:
            client = _FakeClient()
            channel, watcher, delivered = self._setup_watcher(Path(d1), Path(ws), client)
            run(watcher.poll_once())

            client.prs = [{
                "number": 901,
                "title": "chore: bot PR",
                "body": "— DeepSeek",
                "headRefName": "deepseek/chore",
                "headRefOid": "ddd4444",
                "author": {"login": "efty-swarm-bot"},
                "url": "https://github.com/eeftychiou/swarmly/pull/901",
            }]
            outcome = run(watcher.poll_once())
            self.assertEqual(outcome.monitor_wakes, 0)
            self.assertEqual(delivered, [])
            cards = [c for c in channel._topic_cards.values() if c.kind == "approval"]
            self.assertTrue(any("#901" in " ".join(c.items) for c in cards), cards)

    def test_link_of_item_open_in_another_topic_is_refused(self):
        with tempfile.TemporaryDirectory() as d1, tempfile.TemporaryDirectory() as ws:
            client = _FakeClient()
            channel, _watcher, _delivered = self._setup_watcher(Path(d1), Path(ws), client)
            _seed_topic(
                channel.state_link.store,
                160599,
                [_work_link("L1", "https://github.com/eeftychiou/swarmly/issues/884")],
            )
            _seed_topic(channel.state_link.store, 160622, [])

            async def do_link():
                channel.state_link.note_reply(
                    GROUP,
                    160622,
                    "LINK: eeftychiou/swarmly#884 as work\n"
                    "ASSIGN: @agy_dd_bot #884 as developer",
                    named=["@agy_dd_bot"],
                )
                for task in list(getattr(channel.state_link, "_tasks", ())):
                    await task
                for task in list(getattr(channel, "_self_tasks", ())):
                    if not task.done():
                        task.cancel()
                    try:
                        await task
                    except BaseException:
                        pass

            run(do_link())
            topic_b = channel.state_link.store.read(K.topic(160622)) or {}
            self.assertEqual(topic_b.get("links") or [], [])
            sent_b = [t for tid, t in channel._recorded_sends if tid == 160622]
            # #983: work links and assignments are refused in the home topic itself.
            self.assertTrue(any("home topic" in t for t in sent_b), sent_b)

    def test_outsider_pr_with_closes_is_neither_linked_nor_suppressed(self):
        with tempfile.TemporaryDirectory() as d1, tempfile.TemporaryDirectory() as ws:
            client = _FakeClient()
            channel, watcher, delivered = self._setup_watcher(Path(d1), Path(ws), client)
            _seed_topic(
                channel.state_link.store,
                160599,
                [_work_link("L1", "https://github.com/eeftychiou/swarmly/issues/884")],
            )
            run(watcher.poll_once())

            client.prs = [{
                "number": 902,
                "title": "drive-by PR",
                "body": "Closes #884",
                "headRefName": "fix/884-driveby",
                "headRefOid": "eee5555",
                "author": {"login": "stranger"},
                "authorAssociation": "NONE",
                "url": "https://github.com/eeftychiou/swarmly/pull/902",
            }]
            outcome = run(watcher.poll_once())
            self.assertEqual(outcome.monitor_wakes, 0)
            self.assertEqual(delivered, [])
            cards = [c for c in channel._topic_cards.values() if c.kind == "approval"]
            self.assertTrue(any("#902" in " ".join(c.items) for c in cards), cards)
            topic_a = channel.state_link.store.read(K.topic(160599)) or {}
            refs = [link.get("ref") for link in topic_a.get("links") or []]
            self.assertNotIn("https://github.com/eeftychiou/swarmly/pull/902", refs)

    def test_forged_bot_signature_pr_gets_a_card_not_a_turn(self):
        with tempfile.TemporaryDirectory() as d1, tempfile.TemporaryDirectory() as ws:
            client = _FakeClient()
            channel, watcher, delivered = self._setup_watcher(Path(d1), Path(ws), client)
            run(watcher.poll_once())

            client.prs = [{
                "number": 903,
                "title": "spoofed signature",
                "body": "Looks harmless.\n\n— Antigravity",
                "headRefName": "spoof",
                "headRefOid": "fff6666",
                "author": {"login": "stranger"},
                "authorAssociation": "NONE",
                "url": "https://github.com/eeftychiou/swarmly/pull/903",
            }]
            outcome = run(watcher.poll_once())
            self.assertEqual(outcome.monitor_wakes, 0)
            self.assertEqual(delivered, [])
            cards = [c for c in channel._topic_cards.values() if c.kind == "approval"]
            self.assertTrue(any("#903" in " ".join(c.items) for c in cards), cards)

    def test_open_prs_json_fields_pin(self):
        seen_cmds = []

        class _StubClient(GitHubClient):
            def _run(self, args):
                seen_cmds.append(list(args))
                return 0, "[]", ""

        client = _StubClient()
        self.assertEqual(client.open_prs("eeftychiou/swarmly"), [])
        self.assertEqual(len(seen_cmds), 1)
        json_idx = seen_cmds[0].index("--json")
        fields = seen_cmds[0][json_idx + 1].split(",")
        self.assertEqual(
            fields,
            ["number", "body", "headRefOid", "headRefName", "author", "title", "files", "url",
             "mergeable"],
        )
        self.assertNotIn("authorAssociation", fields)


if __name__ == "__main__":      # pragma: no cover
    unittest.main()
