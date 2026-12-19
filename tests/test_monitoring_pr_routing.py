"""Tests for PR monitoring routing and duplicate-link prevention (#894)."""

from __future__ import annotations

import asyncio
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from swarmly.github.client import GitHubError
from swarmly.github.watch import GitHubWatcher
from swarmly.state import keys as K
from swarmly.state.links import LinkLine
from swarmly.state.telegram_store import TelegramStore
from swarmly.telegram.projects import ProjectSettings
from swarmly.telegram.registry_ops import RegistryOps
from swarmly.telegram.state_link import StateLink
from tests.test_state_store import Clock as StoreClock, FakeGroup, FakeIO


HOME_CHAT = -1001234567890
TOPIC_WORK = 160599
TOPIC_HOME = 160622
REPO = "eeftychiou/swarmly"


def _make_watcher(tmp: Path, *, prs, issues=(), link=None, client_extra=None):
    from tests.test_telegram_channel import make_config
    config = make_config(
        agent={"name": "ClaudeBot", "alias": "Claudebot", "role": "coordinator",
               "home_channel_id": HOME_CHAT, "admin_user_id": 1},
        github={"login": "efty-swarm-bot", "poll_minutes": 5},
        limits={"work_in_topics": True, "monitor_turns_per_hour": 10},
        projects={
            "swarmly": {
                "repo": REPO,
                "topics": [TOPIC_WORK, TOPIC_HOME],
                "home_topic": TOPIC_HOME,
                "members": {"Claudebot": {"roles": ["coordinator"]},
                            "Antigravity": {"roles": ["developer"]}},
                "monitoring": True,
            },
        },
        peers={"Antigravity": "@agy_dd_bot"},
        state={"dir": str(tmp)},
    )
    config.projects["swarmly"].home_topic = (HOME_CHAT, TOPIC_HOME)
    client = MagicMock()
    client.notifications.return_value = []
    client.open_issues.return_value = list(issues)
    client.open_prs.return_value = list(prs)
    client.repo_ci_runs.return_value = []
    client.ci_status.side_effect = GitHubError("no checks")
    if client_extra:
        client_extra(client)

    channel = MagicMock()
    channel.config = config
    channel.is_coordinator.return_value = True
    channel.state_link = link
    channel.sent = []

    async def fake_send(text, **kwargs):
        channel.sent.append((text, kwargs))
        return None

    channel.send = AsyncMock(side_effect=fake_send)
    channel.topics = MagicMock()
    channel.topics.name.return_value = "Work"
    channel.topic_for_text.return_value = None
    adapter = MagicMock()
    adapter.respond = AsyncMock(
        return_value=SimpleNamespace(ok=True, text="", error=None, meta={}))
    channel._adapter_for.return_value = adapter
    channel.admitted = None
    channel.run_transport_turn = adapter.respond
    from swarmly.telegram.projects import ProjectRouter
    channel.router = ProjectRouter(list(config.projects.values()), HOME_CHAT)
    watcher = GitHubWatcher(config, client, channel=channel)
    # Seed baseline with empty open lists so the next poll treats *prs* as new.
    watcher.state.monitor_baseline["swarmly"] = {"at": "2026-12-19T11:00:00Z",
                                                 "issues": [], "prs": []}
    watcher.state.monitor_seen["swarmly"] = []
    return watcher, channel, client


async def _make_state_link(topics_dict):
    store = TelegramStore("Claudebot", FakeIO(FakeGroup(StoreClock()), "Claudebot"))
    store.CONFIRM_SECONDS = 0.0
    await store.start()
    await store.claim_lease(10 ** 6)
    for tid, data in topics_dict.items():
        await store.write(K.topic(tid), data)
    ch = SimpleNamespace(
        config=SimpleNamespace(
            identity=SimpleNamespace(alias="Claudebot", name="ClaudeBot",
                                   home_channel_id=HOME_CHAT),
            projects={"swarmly": ProjectSettings(
                key="swarmly", repo=REPO, cwd="",
                topics=[(HOME_CHAT, TOPIC_WORK), (HOME_CHAT, TOPIC_HOME)])},
            peers={}),
        effective_projects=lambda: {"swarmly": ProjectSettings(
            key="swarmly", repo=REPO, cwd="",
            topics=[(HOME_CHAT, TOPIC_WORK), (HOME_CHAT, TOPIC_HOME)])},
        topics=SimpleNamespace(name=lambda *_a: "Work"),
        _work_topic=lambda *_a: True,
        router=SimpleNamespace(project_for=lambda *_a: None),
        send=AsyncMock(),
    )
    link = StateLink(ch)
    link.store = store
    return link


class MonitoringPRRoutingTests(unittest.IsolatedAsyncioTestCase):
    async def test_bot_pr_closing_linked_issue_auto_links_without_home_wake(self):
        with TemporaryDirectory() as tmp:
            link = await _make_state_link({
                TOPIC_WORK: {
                    "topic_id": TOPIC_WORK, "title": "Work", "status": "open",
                    "links": [{
                        "id": "L1", "provider": "github", "kind": "issue",
                        "ref": f"https://github.com/{REPO}/issues/885",
                        "role": "work", "status": "open", "phase": "development",
                        "added_by": "Claudebot", "added_at": "2026-12-19T10:00:00Z",
                    }],
                },
            })
            pr = {
                "number": 889,
                "title": "Fix coordinator freeze handover (#885)",
                "body": "Closes #885\n\n— Antigravity",
                "headRefName": "fix/885-coordinator-freeze",
                "author": {"login": "efty-swarm-bot"},
            }
            watcher, channel, _ = _make_watcher(Path(tmp), prs=[pr], link=link)
            outcome = await watcher.poll_once()

            self.assertEqual(outcome.monitor_wakes, 0)
            channel.run_transport_turn.assert_not_called()
            # PR #889 was auto-linked in TOPIC_WORK and a notice was posted there.
            topic_data = link.store.read(K.topic(TOPIC_WORK)) or {}
            refs = [item.get("ref") for item in topic_data.get("links") or []]
            self.assertIn(f"https://github.com/{REPO}/pull/889", refs)
            self.assertTrue(any(
                kw.get("thread_id") == TOPIC_WORK and "#889" in text
                for text, kw in channel.sent
            ), channel.sent)

    async def test_pr_branch_fallback_and_closed_link_reopen(self):
        with TemporaryDirectory() as tmp:
            link = await _make_state_link({
                TOPIC_WORK: {
                    "topic_id": TOPIC_WORK, "title": "Work", "status": "open",
                    "links": [{
                        "id": "L1", "provider": "github", "kind": "issue",
                        "ref": f"https://github.com/{REPO}/issues/886",
                        "role": "work", "status": "closed", "phase": "done",
                        "added_by": "Claudebot", "added_at": "2026-12-19T10:00:00Z",
                    }],
                },
            })
            pr = {
                "number": 898,
                "title": "Follow-up fix",
                "body": "Follow-up details",
                "headRefName": "fix/886-routing",
                "author": {"login": "contributor"},
            }
            watcher, channel, _ = _make_watcher(
                Path(tmp), prs=[pr], link=link,
                client_extra=lambda c: setattr(c.ref_kind_state, "return_value", ("open", False)),
            )
            outcome = await watcher.poll_once()

            self.assertEqual(outcome.monitor_wakes, 0)
            channel.run_transport_turn.assert_not_called()
            topic_data = link.store.read(K.topic(TOPIC_WORK)) or {}
            refs = [item.get("ref") for item in topic_data.get("links") or []]
            self.assertIn(f"https://github.com/{REPO}/pull/898", refs)
            self.assertEqual(topic_data["links"][0]["status"], "open")

    async def test_bot_pr_without_links_never_wakes_home_topic(self):
        with TemporaryDirectory() as tmp:
            link = await _make_state_link({})
            pr = {
                "number": 899,
                "title": "Bot PR without issue ref",
                "body": "Some change\n\n— Antigravity",
                "headRefName": "fix/misc",
                "author": {"login": "efty-swarm-bot"},
            }
            watcher, channel, _ = _make_watcher(Path(tmp), prs=[pr], link=link)
            outcome = await watcher.poll_once()
            self.assertEqual(outcome.monitor_wakes, 0)
            channel.run_transport_turn.assert_not_called()

    async def test_admin_pr_with_no_refs_goes_to_home_topic(self):
        with TemporaryDirectory() as tmp:
            link = await _make_state_link({})
            pr = {
                "number": 900,
                "title": "Admin cleanup PR",
                "body": "Misc cleanup",
                "headRefName": "cleanup",
                "author": {"login": "eeftychiou"},
            }
            watcher, channel, _ = _make_watcher(Path(tmp), prs=[pr], link=link)
            outcome = await watcher.poll_once()
            self.assertEqual(outcome.monitor_wakes, 1)
            self.assertEqual(outcome.delivered_topics, [(HOME_CHAT, TOPIC_HOME)])
            channel._adapter_for.return_value.respond.assert_called_once()


class DuplicateLinkGuardTests(unittest.TestCase):
    def test_link_of_item_open_in_another_topic_is_refused(self):
        store = TelegramStore("Claudebot", FakeIO(FakeGroup(StoreClock()), "Claudebot"))
        store.CONFIRM_SECONDS = 0.0
        asyncio.run(store.start())
        asyncio.run(store.claim_lease(10 ** 6))
        asyncio.run(store.write(K.topic(TOPIC_WORK), {
            "topic_id": TOPIC_WORK, "title": "Work", "status": "open",
            "links": [{
                "id": "L1", "provider": "github", "kind": "issue",
                "ref": f"https://github.com/{REPO}/issues/884",
                "role": "work", "status": "open", "phase": "development",
                "added_by": "Claudebot", "added_at": "2026-12-19T10:00:00Z",
            }],
        }))
        ops = RegistryOps(store, home=HOME_CHAT, repo=REPO, clock=StoreClock())
        home_topic = ops.topic(TOPIC_HOME, "Home")
        results = ops.apply(home_topic, [LinkLine("#884", "work")], "Claudebot")
        self.assertEqual(len(results), 1)
        self.assertTrue(results[0].startswith("refused:"), results)
        self.assertIn(f"#884 is tracked in topic {TOPIC_WORK}", results[0])
        self.assertEqual(home_topic.links, [])

    def test_reference_link_or_closed_item_in_other_topic_is_allowed(self):
        store = TelegramStore("Claudebot", FakeIO(FakeGroup(StoreClock()), "Claudebot"))
        store.CONFIRM_SECONDS = 0.0
        asyncio.run(store.start())
        asyncio.run(store.claim_lease(10 ** 6))
        asyncio.run(store.write(K.topic(TOPIC_WORK), {
            "topic_id": TOPIC_WORK, "title": "Work", "status": "open",
            "links": [{
                "id": "L1", "provider": "github", "kind": "issue",
                "ref": f"https://github.com/{REPO}/issues/884",
                "role": "work", "status": "open", "phase": "development",
                "added_by": "Claudebot", "added_at": "2026-12-19T10:00:00Z",
            }],
        }))
        ops = RegistryOps(store, home=HOME_CHAT, repo=REPO, clock=StoreClock())
        home_topic = ops.topic(TOPIC_HOME, "Home")
        results = ops.apply(home_topic, [LinkLine("#884", "reference")], "Claudebot")
        self.assertFalse(results[0].startswith("refused:"), results)
        self.assertEqual(len(home_topic.links), 1)


if __name__ == "__main__":      # pragma: no cover
    unittest.main()
