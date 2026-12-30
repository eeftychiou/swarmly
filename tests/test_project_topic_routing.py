"""An item of one project's repository never lands in another project's topic.

Replays two live messages of 30 Dec. The coordinator's last turn was in a topic of project
``alpha`` when a pull request of project ``beta``, linked to no topic, was named in Swarm
pulse: its approval card and, later, its CI result were both posted in ``alpha``'s topic,
because both fell back to the last topic the bot had worked in.
"""

from __future__ import annotations

import asyncio
import dataclasses
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from swarmly.github.client import PRChecks
from swarmly.github.watch import GitHubPollOutcome, GitHubWatcher
from swarmly.telegram.channel import PULSE_TOPIC_NAME
from tests.aio import run
from tests.test_control_center import FakeBot
from tests.test_telegram_channel import GROUP, make_channel, make_config

ALPHA, BETA = "example-org/alpha", "example-org/beta"
A_HOME, A_WORK = 100, 101
B_HOME, B_WORK = 200, 201
PULSE, INBOX = 5555, 999
PR = 42
HEAD = "1234567" + "a" * 33
PROTECTED = "swarmly/telegram/roles/qa-tester.md"


class RoutingCase(unittest.TestCase):
    def channel(self, tmp, *, links=None, beta_home=True, general_turns="allow",
                alpha_enabled=True):
        members = {"Reasonix": {"roles": ["coordinator"]}}
        homes = {"alpha": A_HOME, "beta": B_HOME if beta_home else None}
        config = make_config(
            agent={"alias": "Reasonix", "name": "ReasonixBot", "role": "coordinator"},
            github={"login": "bot", "poll_minutes": 5},
            projects={
                "alpha": {"repo": ALPHA, "topics": [A_HOME, A_WORK], "cwd": tmp,
                          "enabled": alpha_enabled,
                          "members": members},
                "beta": {"repo": BETA, "topics": [B_HOME, B_WORK], "cwd": tmp,
                         "members": members}},
            limits={"admin_inbox_topic_id": INBOX, "general_turns": general_turns})
        config.source_path = Path(tmp) / "config.yaml"
        config.state.dir = tmp
        channel = make_channel(config)
        # The home topic is a field of the shared project record, not of the config file.
        merged = channel.effective_projects
        channel.effective_projects = lambda: {
            key: dataclasses.replace(project, home_topic=homes[key])
            for key, project in merged().items()}
        channel.bot = FakeBot(shared_pin=True)
        channel.control_round = lambda: None
        channel.is_coordinator = lambda *args, **kwargs: True
        channel.topics.remember(GROUP, PULSE, PULSE_TOPIC_NAME, current=True)
        links = dict(links or {})

        def topic_for(refs, repo=None, **_kw):
            for ref in refs:
                found = links.get((str(repo or "").lower(), str(ref).lstrip("#")))
                if found is not None:
                    return GROUP, found
            return None

        channel.state_link.topic_for_refs = topic_for
        channel.state_link.open_topic_for_refs = topic_for
        channel.state_link.closed_topic_for_refs = lambda *a, **k: None
        channel._gh_client = SimpleNamespace(pr_view=lambda repo, number: {
            "number": number, "title": "Fix the query", "author": {"login": "someone"},
            "state": "OPEN", "headRefOid": HEAD, "headRefName": "fix/query",
            "files": [{"path": PROTECTED}], "mergeable": "MERGEABLE",
            "url": f"https://github.com/{repo}/pull/{number}"})
        channel._remember_work_place(GROUP, A_WORK)      # the last turn was in alpha's topic
        return channel

    def say(self, channel, text, thread_id):
        async def go():
            await channel.send(text, chat_id=GROUP, thread_id=thread_id, notice=True)
            waiting = [t for t in list(channel._self_tasks) if not t.done()]
            if waiting:
                await asyncio.gather(*waiting)
        run(go())

    def cards(self, channel):
        return [row.get("message_thread_id") for row in channel.bot.sent
                if str(row.get("text", "")).startswith("🔐 Approval needed")]


class ApprovalCardTests(RoutingCase):
    def test_a_card_named_in_pulse_goes_home_not_to_the_last_topic_worked_in(self):
        with TemporaryDirectory() as tmp:
            channel = self.channel(tmp)
            self.say(channel, f"Open PR: {BETA}#{PR}", PULSE)
            self.assertEqual(self.cards(channel), [B_HOME])

    def test_a_card_named_in_another_projects_topic_goes_to_its_own_home(self):
        with TemporaryDirectory() as tmp:
            channel = self.channel(tmp)
            self.say(channel, f"see {BETA}#{PR}", A_WORK)
            self.assertEqual(self.cards(channel), [B_HOME])

    def test_the_linked_topic_still_wins(self):
        with TemporaryDirectory() as tmp:
            channel = self.channel(tmp, links={(BETA, str(PR)): B_WORK})
            self.say(channel, f"see {BETA}#{PR}", A_WORK)
            self.assertEqual(self.cards(channel), [B_WORK])

    def test_a_link_in_another_projects_topic_does_not_decide(self):
        with TemporaryDirectory() as tmp:
            channel = self.channel(tmp, links={(BETA, str(PR)): A_WORK})
            self.say(channel, f"see {BETA}#{PR}", PULSE)
            self.assertEqual(self.cards(channel), [B_HOME])

    def test_without_a_home_topic_the_card_goes_to_the_admin_inbox(self):
        with TemporaryDirectory() as tmp:
            channel = self.channel(tmp, beta_home=False)
            self.say(channel, f"see {BETA}#{PR}", A_WORK)
            self.assertEqual(self.cards(channel), [INBOX])


class CIResultTests(RoutingCase):
    def wake(self, channel, tmp, thread_id, *, project=None, repo=BETA):
        turns = []

        async def turn(project_, chat_id, thread, text, **_kw):
            turns.append((getattr(project_, "key", None), chat_id, thread))
            return SimpleNamespace(ok=True, text="")

        watcher = GitHubWatcher(channel.config, client=SimpleNamespace(),
                                state_path=Path(tmp) / "gh.json", channel=channel)
        watcher._run_turn = turn
        watch = {"repo": repo, "number": PR, "chat_id": GROUP, "thread_id": thread_id,
                 "project": project, "created_at": time.time()}
        checks = PRChecks(number=PR, head_sha=HEAD, state="success", total=3, passed=3)
        run(watcher._wake_on_ci(watch, checks, GitHubPollOutcome(), channel.router))
        return turns

    def test_a_watch_stored_from_pulse_wakes_in_the_projects_home(self):
        with TemporaryDirectory() as tmp:
            channel = self.channel(tmp, general_turns="never")
            self.assertEqual(self.wake(channel, tmp, PULSE), [("beta", GROUP, B_HOME)])

    def test_a_watch_stored_from_another_projects_topic_wakes_in_its_own(self):
        with TemporaryDirectory() as tmp:
            channel = self.channel(tmp)
            self.assertEqual(self.wake(channel, tmp, A_WORK, project="alpha"),
                             [("beta", GROUP, B_HOME)])

    def test_the_linked_topic_wins(self):
        with TemporaryDirectory() as tmp:
            channel = self.channel(tmp, links={(BETA, str(PR)): B_WORK})
            self.assertEqual(self.wake(channel, tmp, A_WORK), [("beta", GROUP, B_WORK)])

    def test_a_bot_waiting_in_the_projects_own_topic_is_woken_there(self):
        with TemporaryDirectory() as tmp:
            channel = self.channel(tmp)
            self.assertEqual(self.wake(channel, tmp, B_WORK), [("beta", GROUP, B_WORK)])

    def test_the_watch_records_the_pull_requests_own_project(self):
        with TemporaryDirectory() as tmp:
            channel = self.channel(tmp)
            self.say(channel, f"see {BETA}#{PR}", A_WORK)
            from swarmly.github.watch import CIWatchState, ci_state_file_for
            saved = CIWatchState.load(ci_state_file_for(channel.config)).watches
            self.assertEqual([w["project"] for w in saved.values()], ["beta"])


class GitHubEventTests(RoutingCase):
    def test_an_event_ignores_a_link_in_another_projects_topic(self):
        with TemporaryDirectory() as tmp:
            channel = self.channel(tmp, links={(BETA, str(PR)): A_WORK})
            watcher = GitHubWatcher(channel.config, client=SimpleNamespace(),
                                    state_path=Path(tmp) / "gh.json", channel=channel)
            project = channel.effective_projects()["beta"]
            self.assertEqual(run(watcher._event_place(project, BETA, PR)), (GROUP, B_HOME))


class PausedProjectTests(CIResultTests):
    """A paused project still owns its topics: nothing of another project lands there."""

    def channel(self, tmp, **kwargs):
        return super().channel(tmp, alpha_enabled=False, **kwargs)

    def test_a_card_ignores_a_link_in_a_paused_projects_topic(self):
        with TemporaryDirectory() as tmp:
            channel = self.channel(tmp, links={(BETA, str(PR)): A_WORK})
            self.say(channel, f"see {BETA}#{PR}", PULSE)
            self.assertEqual(self.cards(channel), [B_HOME])

    def test_a_card_with_no_home_topic_leaves_a_paused_projects_topic(self):
        with TemporaryDirectory() as tmp:
            channel = self.channel(tmp, beta_home=False)
            self.say(channel, f"see {BETA}#{PR}", A_WORK)
            self.assertEqual(self.cards(channel), [INBOX])

    def test_a_ci_result_ignores_a_link_in_a_paused_projects_topic(self):
        with TemporaryDirectory() as tmp:
            channel = self.channel(tmp, links={(BETA, str(PR)): A_WORK})
            self.assertEqual(self.wake(channel, tmp, A_WORK), [("beta", GROUP, B_HOME)])

    def test_an_event_ignores_a_link_in_a_paused_projects_topic(self):
        with TemporaryDirectory() as tmp:
            channel = self.channel(tmp, links={(BETA, str(PR)): A_WORK})
            watcher = GitHubWatcher(channel.config, client=SimpleNamespace(),
                                    state_path=Path(tmp) / "gh.json", channel=channel)
            project = channel.effective_projects()["beta"]
            self.assertEqual(run(watcher._event_place(project, BETA, PR)), (GROUP, B_HOME))

    def test_work_still_does_not_run_in_a_paused_projects_topic(self):
        with TemporaryDirectory() as tmp:
            channel = self.channel(tmp)
            self.assertIsNone(channel._project_owning_topic(GROUP, A_WORK))


if __name__ == "__main__":
    unittest.main()
