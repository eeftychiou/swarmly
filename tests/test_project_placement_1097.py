"""Acceptance tests for #1097: item placement by repository, last check, Admin inbox names.

Driven through the transport and watcher paths, so the parent commit fails on assertions.
"""

from __future__ import annotations

import time
import dataclasses
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from swarmly.github.client import PRChecks
from swarmly.github.watch import GitHubPollOutcome, GitHubWatcher
from swarmly.state import keys as K
from swarmly.telegram import owed as ow
from tests.aio import run
from tests.test_bot_names_1082 import BotNameCase
from tests.test_build_record_1067 import T1, T2, work_link
from tests.test_project_topic_routing import (
    ALPHA, BETA, A_HOME, A_WORK, B_HOME, B_WORK, GROUP, INBOX, PR, HEAD,
    RoutingCase,
)
from tests.test_telegram_channel import ADMIN_ID, event


class Placement1097Case(RoutingCase):
    def channel(self, tmp, **kw):
        ch = super().channel(tmp, **kw)
        for tid, name in ((A_HOME, "alpha home"), (A_WORK, "alpha work"),
                          (B_HOME, "beta home"), (B_WORK, "beta work")):
            ch.topics.remember(GROUP, tid, name)
        return ch

    def table(self, channel):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        store = ow.OwedStore("Reasonix", state_dir=Path(directory.name), clock=lambda: 1000.0)
        channel.owed_store = lambda: store
        channel._test_table = (directory, store)
        return store

    def row(self, channel, *, repo=None, topic="", kind="fix", item=f"#{PR}", **fields):
        fields.setdefault("debtor", "Reasonix")
        fields.setdefault("owes", "a new head on #42")
        if kind in ("fix", "verdict", "merge"):
            fields.setdefault("head", "abcdef1")
        row = ow.Row(kind=kind, item=item, topic=topic, **fields)
        if repo is not None:
            row.repo = repo
        return row


class ReminderPlacementTests(Placement1097Case):
    def test_a_reminder_for_alpha_in_a_beta_topic_goes_to_alpha_home(self):
        with TemporaryDirectory() as tmp:
            channel = self.channel(tmp)
            channel.config.limits.stall_minutes = 30
            store = self.table(channel)
            token = channel.topics.context(GROUP, B_WORK)
            store.save_all([self.row(channel, repo=ALPHA, topic=token,
                                     updated_at=1000.0, created_at=1000.0)])
            targets = []
            channel._run_owed_task = lambda text, chat, thread, name, **kw: targets.append(
                (chat, thread))
            channel.owed_guard_tick(now=1000.0 + 31 * 60)
            self.assertEqual(targets, [(GROUP, A_HOME)],
                             "the reminder went to the topic where the item was mentioned")

    def test_a_wake_for_alpha_in_a_beta_topic_goes_to_alpha_home(self):
        with TemporaryDirectory() as tmp:
            channel = self.channel(tmp)
            store = self.table(channel)
            token = channel.topics.context(GROUP, B_WORK)
            store.save_all([self.row(
                channel, repo=ALPHA, topic=token, kind="progress", item=f"#{PR}",
                debtor="Reasonix", owes="progress on #42", observed="blocked",
                woken="ok", created_at=1000.0, updated_at=1000.0)])
            targets = []
            channel._run_owed_task = lambda text, chat, thread, name, **kw: targets.append(
                (chat, thread))
            channel.owed_wake_tick(now=1000.0)
            self.assertEqual(targets, [(GROUP, A_HOME)],
                             "the wake went to the topic where the item was mentioned")

    def test_the_same_number_in_two_projects_is_two_rows_with_their_own_reminders(self):
        with TemporaryDirectory() as tmp:
            channel = self.channel(
                tmp, links={(ALPHA, str(PR)): A_WORK, (BETA, str(PR)): B_WORK})
            channel.config.limits.stall_minutes = 30
            store = self.table(channel)
            ev = event("anything", chat_id=GROUP, thread_id=B_WORK, message_id=10)
            channel.apply_wait_lines(
                f"WAIT progress {ALPHA}#{PR} from Reasonix\n"
                f"WAIT progress {BETA}#{PR} from Reasonix", ev)
            rows = store.load()
            self.assertEqual(len(rows), 2, rows)
            self.assertEqual({r.repo for r in rows}, {ALPHA, BETA})
            self.assertEqual(len({r.id for r in rows}), 2, "rows collided in the store")
            targets = []
            channel._run_owed_task = lambda text, chat, thread, name, **kw: targets.append(
                (chat, thread))
            moment = max(r.updated_at for r in rows) + 31 * 60
            channel.owed_guard_tick(now=moment)
            self.assertEqual(sorted(targets),
                             sorted([(GROUP, A_WORK), (GROUP, B_WORK)]),
                             "both projects' rows were not reminded in their own topics")

    def test_a_paused_projects_topic_is_still_foreign_through_the_tick(self):
        with TemporaryDirectory() as tmp:
            channel = self.channel(tmp, beta_enabled=False,
                                   links={(ALPHA, str(PR)): A_WORK})
            channel.config.limits.stall_minutes = 30
            store = self.table(channel)
            token = channel.topics.context(GROUP, B_WORK)
            store.save_all([self.row(channel, repo=ALPHA, topic=token,
                                     updated_at=1000.0, created_at=1000.0)])
            targets = []
            channel._run_owed_task = lambda text, chat, thread, name, **kw: targets.append(
                (chat, thread))
            channel.owed_guard_tick(now=1000.0 + 31 * 60)
            self.assertEqual(targets, [(GROUP, A_WORK)],
                             "a paused project's topic was treated as a valid place")

    def test_an_unresolved_repo_does_not_select_a_topic_by_number_alone(self):
        with TemporaryDirectory() as tmp:
            channel = self.channel(tmp, links={(ALPHA, str(PR)): A_WORK})
            row = SimpleNamespace(opened_by="", key_extra="", item=f"#{PR}", topic="")
            self.assertEqual(channel._owed_row_place(row), (None, None),
                             "a bare number selected another project's topic")

    def test_a_new_wait_row_records_its_repository(self):
        with TemporaryDirectory() as tmp:
            channel = self.channel(tmp)
            store = self.table(channel)
            ev = event("anything", chat_id=GROUP, thread_id=B_WORK, message_id=10)
            channel.apply_wait_lines(f"WAIT progress {ALPHA}#{PR} from Reasonix", ev)
            rows = store.load()
            self.assertEqual(len(rows), 1)
            self.assertEqual(getattr(rows[0], "repo", ""), ALPHA,
                             "the new owed row did not store its repository")

    def test_the_admin_inbox_line_names_the_project(self):
        with TemporaryDirectory() as tmp:
            channel = self.channel(tmp)
            store = self.table(channel)
            token = channel.topics.context(GROUP, B_WORK)
            row = self.row(channel, repo=ALPHA, topic=token, kind="admin", item=f"#{PR}",
                           debtor="admin", owes="a question on #42")
            store.save_all([row])
            channel.current_coordinator = lambda *a, **k: "Reasonix"
            run(channel._sync_admin_owed_card(now=1000.0))
            bodies = [m.get("text", "") for m in channel.bot.sent
                      if m.get("message_thread_id") == INBOX]
            self.assertTrue(bodies, "no Admin inbox line was posted")
            self.assertTrue(any("alpha" in body for body in bodies), bodies)


class LastCheckTests(Placement1097Case):
    def test_a_message_for_alpha_sent_to_a_beta_topic_is_redirected_and_logged(self):
        with TemporaryDirectory() as tmp:
            channel = self.channel(tmp)
            channel._sender = None
            with self.assertLogs("swarmly.telegram", level="ERROR") as logs:
                run(channel.send(f"CI finished on {ALPHA}#{PR}: success",
                                 chat_id=GROUP, thread_id=B_WORK, notice=True))
            self.assertEqual(len(channel.bot.sent), 1)
            self.assertEqual(channel.bot.sent[0].get("message_thread_id"), A_HOME,
                             "the wrong-topic message was not redirected to alpha's home")
            self.assertTrue(any("placement" in line.lower() or "redirect" in line.lower()
                                for line in logs.output), logs.output)

    def test_a_reminder_carrying_its_item_repo_is_redirected_by_the_last_check(self):
        with TemporaryDirectory() as tmp:
            channel = self.channel(tmp)
            channel.config.limits.stall_minutes = 30
            store = self.table(channel)
            token = channel.topics.context(GROUP, B_WORK)
            store.save_all([self.row(channel, repo=ALPHA, topic=token,
                                     updated_at=1000.0, created_at=1000.0)])
            # Force the placement to the wrong topic so the send-time check is exercised.
            channel._owed_row_place = lambda row, **kw: (GROUP, B_WORK)
            targets = []
            channel._run_own_task = lambda text, chat, thread, name: targets.append(
                (chat, thread))
            with self.assertLogs("swarmly.telegram", level="ERROR") as logs:
                channel.owed_guard_tick(now=1000.0 + 31 * 60)
            self.assertEqual(targets, [(GROUP, A_HOME)],
                             "the reminder carrying item_repo was not redirected")
            self.assertTrue(any("placement" in line.lower() for line in logs.output))

    def test_the_first_item_mention_decides_where_a_notice_goes(self):
        with TemporaryDirectory() as tmp:
            channel = self.channel(tmp)
            channel._sender = None
            run(channel.send(
                f"CI finished on {ALPHA}#{PR}: success; see {BETA}#{PR}",
                chat_id=GROUP, thread_id=B_WORK, notice=True))
            self.assertEqual(channel.bot.sent[-1].get("message_thread_id"), A_HOME)

    def test_switching_placement_guard_off_keeps_the_old_place(self):
        with TemporaryDirectory() as tmp:
            channel = self.channel(tmp)
            channel.config.projects["alpha"].placement_guard = False
            channel._rebuild_router()
            channel._sender = None
            run(channel.send(f"CI finished on {ALPHA}#{PR}: success",
                             chat_id=GROUP, thread_id=B_WORK, notice=True))
            self.assertEqual(channel.bot.sent[0].get("message_thread_id"), B_WORK,
                             "switched-off project still redirected the message")


class FixFirst1097Tests(Placement1097Case):
    """Regression tests for the QA/Security blockers on #1097."""

    def test_cross_chat_redirect_uses_the_new_chat_and_drops_reply_to(self):
        other_chat = -1009876543210
        with TemporaryDirectory() as tmp:
            channel = self.channel(tmp)
            channel.config.projects["beta"].topics = [
                (other_chat, B_WORK), (None, B_HOME)]
            channel._rebuild_router()
            channel.topics.remember(other_chat, B_WORK, "beta work other chat")
            channel._sender = None
            run(channel.send(f"CI finished on {ALPHA}#{PR}: success",
                             chat_id=other_chat, thread_id=B_WORK,
                             reply_to_message_id=777, notice=True))
            sent = channel.bot.sent[-1]
            self.assertEqual((sent.get("chat_id"), sent.get("message_thread_id")),
                             (GROUP, A_HOME),
                             "a cross-chat redirect kept the old chat or thread")
            self.assertIsNone(sent.get("reply_to_message_id"),
                              "a redirected message kept the stale reply_to id")

    def test_a_callable_token_post_redirected_to_the_admin_inbox_is_barred(self):
        with TemporaryDirectory() as tmp:
            channel = self.channel(tmp)
            current = channel.effective_projects
            channel.effective_projects = lambda: {
                key: dataclasses.replace(project,
                                         home_topic=(None if key == "alpha"
                                                     else project.home_topic))
                for key, project in current().items()}
            channel._rebuild_router()
            channel.state_link.backend = "telegram"
            channel._sender = None
            out = run(channel.send(lambda: f"CI finished on {ALPHA}#{PR}: success",
                                   chat_id=GROUP, thread_id=B_WORK, token=True,
                                   item_repo=ALPHA, item_number=PR))
            self.assertIsNone(out, "a token-space callable bypassed token_barred")
            self.assertEqual(channel.bot.sent, [],
                             "a token-space callable was posted in the Admin inbox")

    def test_a_token_reply_citing_another_projects_item_stays_where_it_was_sent(self):
        with TemporaryDirectory() as tmp:
            channel = self.channel(tmp)
            channel.state_link.backend = "telegram"
            channel._sender = None
            run(channel.send(f"See https://github.com/{ALPHA}/pull/{PR} for details.",
                             chat_id=GROUP, thread_id=B_WORK, token=True))
            self.assertEqual(len(channel.bot.sent), 1)
            self.assertEqual(channel.bot.sent[0].get("message_thread_id"), B_WORK,
                             "a token reply citing an item of another project was moved")

    def test_a_wake_with_no_home_or_inbox_is_not_sent_to_general(self):
        with TemporaryDirectory() as tmp:
            channel = self.channel(tmp)
            channel.config.limits.admin_inbox_topic_id = 0
            channel._admin_inbox_thread_id = None
            current = channel.effective_projects
            channel.effective_projects = lambda: {
                key: dataclasses.replace(project,
                                         home_topic=(None if key == "alpha"
                                                     else project.home_topic))
                for key, project in current().items()}
            channel._rebuild_router()
            store = self.table(channel)
            token = channel.topics.context(GROUP, B_WORK)
            store.save_all([self.row(
                channel, repo=ALPHA, topic=token, kind="progress", item=f"#{PR}",
                debtor="Reasonix", owes="progress on #42", observed="blocked",
                woken="ok", created_at=1000.0, updated_at=1000.0)])
            targets = []
            channel._run_owed_task = lambda text, chat, thread, name, **kw: targets.append(
                (chat, thread))
            channel.owed_wake_tick(now=1000.0)
            self.assertEqual(targets, [],
                             "a wake with no home topic or Admin inbox woke General")

    def test_ci_result_with_no_home_and_no_admin_inbox_is_an_error(self):
        with TemporaryDirectory() as tmp:
            channel = self.channel(tmp, beta_home=False)
            channel.config.limits.admin_inbox_topic_id = 0
            channel._admin_inbox_thread_id = None
            watcher = GitHubWatcher(channel.config, client=SimpleNamespace(),
                                    state_path=Path(tmp) / "gh.json", channel=channel)
            watch = {"repo": BETA, "number": PR, "chat_id": GROUP, "thread_id": 333,
                     "project": "beta", "created_at": time.time()}
            checks = PRChecks(number=PR, head_sha=HEAD, state="success", total=3, passed=3)
            outcome = GitHubPollOutcome()
            run(watcher._wake_on_ci(watch, checks, outcome, channel.router))
            self.assertEqual(outcome.ci_wakes, 0,
                             "a CI result counted as delivered with no Admin inbox")
            self.assertTrue(outcome.errors,
                            "a CI result with nowhere to go reported no error")
            general = [m for m in channel.bot.sent
                       if m.get("message_thread_id") in (None, 0)]
            self.assertEqual(general, [], "the CI result was posted in General")

    def test_switching_placement_guard_off_restores_raw_owed_placement(self):
        with TemporaryDirectory() as tmp:
            channel = self.channel(tmp)
            token = channel.topics.context(GROUP, B_WORK)
            row = self.row(channel, repo=ALPHA, topic=token)
            self.assertEqual(channel._owed_row_place(row), (GROUP, A_HOME))
            channel.config.projects["alpha"].placement_guard = False
            channel._rebuild_router()
            self.assertEqual(channel._owed_row_place(row), (GROUP, B_WORK),
                             "placement_guard off still used the repo placement")

    def test_reminder_switch_off_uses_the_old_topic_and_admin_prefix_disappears(self):
        with TemporaryDirectory() as tmp:
            channel = self.channel(tmp)
            channel.config.limits.stall_minutes = 30
            channel.config.projects["alpha"].placement_guard = False
            channel._rebuild_router()
            store = self.table(channel)
            token = channel.topics.context(GROUP, B_WORK)
            store.save_all([self.row(channel, repo=ALPHA, topic=token,
                                     updated_at=1000.0, created_at=1000.0)])
            targets = []
            channel._run_owed_task = lambda text, chat, thread, name, **kw: targets.append(
                (chat, thread))
            channel.owed_guard_tick(now=1000.0 + 31 * 60)
            self.assertEqual(targets, [(GROUP, B_WORK)],
                             "switched-off reminder did not use the old topic")

    def test_admin_owed_prefix_off_and_route_new_pr_switch_off(self):
        with TemporaryDirectory() as tmp:
            channel = self.channel(tmp, links={(BETA, str(PR)): A_WORK})
            channel.config.projects["beta"].placement_guard = False
            channel.config.projects["alpha"].placement_guard = False
            channel._rebuild_router()
            watcher = GitHubWatcher(channel.config, client=SimpleNamespace(),
                                    state_path=Path(tmp) / "gh.json", channel=channel)
            project = channel.effective_projects()["beta"]
            raw = {"number": PR, "author": {"login": "someone"}, "body": "",
                   "title": "x"}
            self.assertTrue(run(watcher._route_new_pr(project, raw)),
                            "switched-off watcher stopped treating a foreign link as linked")
            store = self.table(channel)
            token = channel.topics.context(GROUP, B_WORK)
            store.save_all([self.row(channel, repo=ALPHA, topic=token, kind="admin",
                                     item=f"#{PR}", debtor="admin",
                                     owes="a question on #42")])
            channel.current_coordinator = lambda *a, **k: "Reasonix"
            run(channel._sync_admin_owed_card(now=1000.0))
            bodies = [m.get("text", "") for m in channel.bot.sent
                      if m.get("message_thread_id") == INBOX]
            self.assertTrue(bodies)
            self.assertNotIn("alpha ", bodies[0],
                             "switched-off Admin inbox line kept the project prefix")

    def test_ci_result_switch_off_uses_the_old_fallback(self):
        with TemporaryDirectory() as tmp:
            channel = self.channel(tmp, beta_home=False)
            channel.config.projects["beta"].placement_guard = False
            channel._rebuild_router()
            watcher = GitHubWatcher(channel.config, client=SimpleNamespace(),
                                    state_path=Path(tmp) / "gh.json", channel=channel)
            project = channel.effective_projects()["beta"]
            place = run(watcher._ci_wake_place(project, BETA, PR, (GROUP, 333)))
            self.assertEqual(place, (GROUP, None),
                             "switched-off CI result still went to the Admin inbox")


class DeferredPlacementTests(Placement1097Case):
    def test_a_ci_result_with_no_home_topic_goes_to_the_admin_inbox(self):
        with TemporaryDirectory() as tmp:
            channel = self.channel(tmp, beta_home=False)
            turns = []

            async def turn(*args, **kwargs):
                turns.append((args, kwargs))
                return SimpleNamespace(ok=True, text="")

            watcher = GitHubWatcher(channel.config, client=SimpleNamespace(),
                                    state_path=Path(tmp) / "gh.json", channel=channel)
            watcher._run_turn = turn
            watch = {"repo": BETA, "number": PR, "chat_id": GROUP, "thread_id": 333,
                     "project": "beta", "created_at": time.time()}
            checks = PRChecks(number=PR, head_sha=HEAD, state="success", total=3, passed=3)
            outcome = GitHubPollOutcome()
            run(watcher._wake_on_ci(watch, checks, outcome, channel.router))
            inbox = [m for m in channel.bot.sent
                     if m.get("message_thread_id") == INBOX]
            general = [m for m in channel.bot.sent
                       if m.get("message_thread_id") in (None, 0)
                       and "CI" in str(m.get("text", ""))]
            self.assertTrue(inbox, "the CI result did not land in the Admin inbox")
            self.assertIn("beta:", "\n".join(str(m.get("text", "")) for m in inbox))
            self.assertEqual(general, [], "the CI result was posted in General")
            self.assertEqual(turns, [], "a model turn ran for the no-home project")

    def test_route_new_pr_ignores_an_open_or_closed_foreign_link(self):
        for case in ("open", "closed", "paused"):
            with self.subTest(case=case), TemporaryDirectory() as tmp:
                channel = self.channel(
                    tmp, alpha_enabled=(case != "paused"),
                    links={(BETA, str(PR)): A_WORK} if case == "open" else {})
                if case == "closed":
                    channel.state_link.closed_topic_for_refs = (
                        lambda refs, repo=None, **kw: (GROUP, A_WORK))
                channel._gh_client = SimpleNamespace(
                    ref_kind_state=lambda repo, number: ("open", True))
                watcher = GitHubWatcher(
                    channel.config, client=SimpleNamespace(),
                    state_path=Path(tmp) / "gh.json", channel=channel)
                project = channel.effective_projects()["beta"]
                raw = {"number": PR, "author": {"login": "someone"}, "body": "",
                       "title": "x"}
                answer = run(watcher._route_new_pr(project, raw))
                self.assertFalse(answer, f"{case} foreign link counted as linked")

    def test_a_new_item_card_ignores_open_closed_and_paused_foreign_links(self):
        for case in ("open", "closed", "paused"):
            with self.subTest(case=case), TemporaryDirectory() as tmp:
                channel = self.channel(
                    tmp, alpha_enabled=(case != "paused"),
                    links={(BETA, str(PR)): A_WORK} if case == "open" else {})
                if case == "closed":
                    channel.state_link.closed_topic_for_refs = (
                        lambda refs, repo=None, **kw: (GROUP, A_WORK))
                client = SimpleNamespace(
                    open_issues=lambda repo, limit=100: [],
                    open_prs=lambda repo, limit=30: [
                        {"number": PR, "title": "Fix", "author": {"login": "someone"},
                         "body": ""}])
                watcher = GitHubWatcher(channel.config, client=client,
                                        state_path=Path(tmp) / "gh.json", channel=channel)
                watcher.state.monitor_baseline["beta"] = {"at": "now", "issues": [],
                                                          "prs": []}
                watcher.state.monitor_seen["beta"] = []
                outcome = GitHubPollOutcome()
                project = channel.effective_projects()["beta"]
                run(watcher._poll_monitoring(project, channel.router, outcome))
                self.assertEqual(outcome.monitor_cards, 1,
                                 f"{case} foreign link hid the new item's approval card")

    def test_repo_ci_ignores_open_closed_and_paused_foreign_links(self):
        for case in ("open", "closed", "paused"):
            with self.subTest(case=case), TemporaryDirectory() as tmp:
                channel = self.channel(
                    tmp, alpha_enabled=(case != "paused"),
                    links={(BETA, str(PR)): A_WORK} if case == "open" else {})
                if case == "closed":
                    channel.state_link.closed_topic_for_refs = (
                        lambda refs, repo=None, **kw: (GROUP, A_WORK))
                checks = [PRChecks(number=PR, head_sha=HEAD, state="pending", total=3,
                                   passed=0),
                          PRChecks(number=PR, head_sha=HEAD, state="success", total=3,
                                   passed=3)]
                client = SimpleNamespace(
                    open_issues=lambda repo, limit=100: [],
                    open_prs=lambda repo, limit=30: [],
                    open_pr_checks=lambda repo, limit=30: [checks.pop(0)])
                watcher = GitHubWatcher(channel.config, client=client,
                                        state_path=Path(tmp) / "gh.json", channel=channel)
                turns = []

                async def turn(project, chat, thread, text, **_kw):
                    turns.append((chat, thread))
                    return SimpleNamespace(ok=True, text="")

                watcher._run_turn = turn
                project = channel.effective_projects()["beta"]
                run(watcher._poll_repo_ci(project, channel.router, GitHubPollOutcome()))
                run(watcher._poll_repo_ci(project, channel.router, GitHubPollOutcome()))
                self.assertEqual(turns, [],
                                 f"a PR with only a {case} foreign link woke a coordinator")


class DashboardPlacementSwitchTests(unittest.TestCase):
    """AGENTS.md §6: the dashboard switch writes the same CONTROL line."""

    def test_dashboard_control_exists_and_writes_the_same_line(self):
        from swarmly.telegram import control
        from swarmly.telegram.desk.actions import DeskActions
        from tests.test_desk_web import desk_config, real_state

        self.assertIsNotNone(control.control("project.placement_guard"))
        with TemporaryDirectory() as tmp:
            state = real_state(tmp)
            run(state.link.store.start())
            notes = []

            async def send_note(text):
                notes.append(text)

            actions = DeskActions(desk_config(tmp), state=state, send_note=send_note)
            rows = {row["action"]: row for row in actions.controls()["controls"]}
            self.assertIn("project.placement_guard", rows)
            self.assertEqual(rows["project.placement_guard"]["where"], "project")

            async def seed():
                await state.link.admin_write("project/app", {
                    "repo": "org/app", "state": "active", "enabled": True,
                    "members": {}, "topics": [], "monitoring": True,
                    "home_coordination": False, "clean_names": True,
                    "placement_guard": True, "home_topic": None})

            run(seed())
            # Turning the guard off widens accepted placement, so off asks a second tap;
            # turning it on is one tap.
            off = run(actions.act({"action": "project.placement_guard",
                                   "target": "app", "value": "off"}))
            self.assertTrue(off.get("confirm"), off)
            done = run(actions.act({"code": off["confirm"]}))
            self.assertTrue(done.get("ok"), done)
            self.assertTrue(any("CONTROL project.placement_guard" in n
                                and "target=app" in n and "value=off" in n
                                for n in notes), notes)
            notes.clear()
            on = run(actions.act({"action": "project.placement_guard",
                                  "target": "app", "value": "on"}))
            self.assertTrue(on.get("ok"), on)
            self.assertNotIn("confirm", on)
            self.assertTrue(any("CONTROL project.placement_guard" in n
                                and "value=on" in n for n in notes), notes)


class SwitchCommand1097Tests(BotNameCase):
    def test_the_project_command_switches_placement_guard_off(self):
        with TemporaryDirectory() as tmp:
            self.start_swarm(tmp, topics=(
                (T1, "Build 1067", (work_link(assignees=()),)),
                (T2, "Other work", ())))
            coord = self.channels["Claudebot"]

            async def go():
                await coord.handle_event(event(
                    "/project placement-guard app off", author_id=ADMIN_ID,
                    username="admin", is_bot=False, thread_id=T2, message_id=900))
                for task in list(getattr(coord.state_link, "_tasks", ())):
                    if not task.done():
                        await task
                await coord.state_link.store.refresh()

            run(go())
            record = coord.state_link.store.read(K.project("app")) or {}
            self.assertIs(record.get("placement_guard"), False,
                          "the command did not write the project switch")


if __name__ == "__main__":
    unittest.main()
