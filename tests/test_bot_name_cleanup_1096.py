"""Acceptance tests for #1096: clean bot names before storage, repair old rows, per-project switch.

Driven through the transport paths (WAIT lines, ASSIGN lines, PLAN directives, the owed
sweep and the /project command), so the parent commit fails on assertions.
"""

from __future__ import annotations

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from swarmly.telegram import owed as ow
from swarmly.telegram import owed_guard as guard
from tests.aio import run
from tests.test_bot_names_1082 import BotNameCase
from tests.test_build_record_1067 import T1, T2, work_link
from tests.test_joint_plans_1069 import PlanCase, REPO, TOPIC, plan_key
from tests.test_telegram_channel import ADMIN_ID, GROUP, event, make_channel, make_config

MEMBERS = {
    "Hermes": {"roles": ["coordinator"]},
    "Antigravity": {"roles": ["qa-tester"]},
    "Codex": {"roles": ["developer"]},
}


class WaitNameTests(unittest.TestCase):
    """WAIT lines clean the debtor to the project member before the row is stored."""

    def channel(self, *, clean_names=True, members=None):
        config = make_config(
            projects={"app": {"repo": "org/app", "topics": [307],
                              "members": dict(members if members is not None else MEMBERS)}},
            peers={"Antigravity": "AntigravityBot", "Codex": "CodexBot"})
        channel = make_channel(config)
        if not clean_names:
            channel.config.projects["app"].clean_names = False
        channel.bot = object()
        channel._rebuild_router()
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        store = ow.OwedStore("Hermes", state_dir=Path(directory.name), clock=lambda: 1000.0)
        channel.owed_store = lambda: store
        channel._test_table = (directory, store)
        channel.topics.remember(GROUP, 307, "work")
        return channel

    def say(self, channel, line):
        ev = event("anything", chat_id=GROUP, thread_id=307, message_id=90)
        return channel.apply_wait_lines(line, ev)

    def test_every_spelling_is_stored_as_the_same_member(self):
        channel = self.channel()
        for raw in ("Antigravity,", "@antigravity.", "ANTIGRAVITY", "@Antigravity,"):
            with self.subTest(raw=raw):
                self.say(channel, f"WAIT progress #166 from {raw}")
                rows = channel._test_table[1].load()
                self.assertEqual([r.debtor for r in rows], ["Antigravity"],
                                 f"{raw!r} was not stored as the member")
        self.assertEqual(len(channel._test_table[1].load()), 1,
                         "spellings of one member opened several rows")

    def test_a_comma_line_earns_its_normal_reminder(self):
        channel = self.channel()
        self.say(channel, "WAIT progress #166 from Antigravity,")
        row = channel._test_table[1].load()[0]
        stalled = guard.stalls([row], now=1000.0 + 31 * 60, minutes=30)
        self.assertEqual([(s.step, s.debtor) for s in stalled],
                         [("reminder", "Antigravity")],
                         "the comma line got no normal reminder")

    def test_an_unknown_name_is_refused_and_lists_the_members(self):
        channel = self.channel()
        said = self.say(channel, "WAIT progress #166 from @Nobody,")
        self.assertEqual(channel._test_table[1].load(), [],
                         "an unknown name was stored")
        self.assertIn("WAIT refused", said)
        for member in MEMBERS:
            self.assertIn(member, said, f"valid member {member} missing from the refusal")

    def test_the_switch_off_keeps_the_written_name(self):
        channel = self.channel(clean_names=False)
        self.say(channel, "WAIT progress #166 from Antigravity,")
        rows = channel._test_table[1].load()
        self.assertEqual([r.debtor for r in rows], ["Antigravity,"],
                         "a switched-off project still cleaned the name")

    def test_a_known_bot_outside_the_roster_keeps_its_canonical_alias(self):
        channel = self.channel(members={"Hermes": {"roles": ["coordinator"]},
                                        "Antigravity": {"roles": ["qa-tester"]}})
        self.say(channel, "WAIT progress #166 from Codex,")
        rows = channel._test_table[1].load()
        self.assertEqual([r.debtor for r in rows], ["Codex"],
                         "a known non-member bot was refused at the wait line")


class DashboardControlTests(unittest.TestCase):
    """AGENTS.md §6: the dashboard switch writes the same CONTROL line."""

    def test_dashboard_control_exists_and_writes_the_same_line(self):
        from swarmly.telegram import control
        from swarmly.telegram.desk.actions import DeskActions
        from tests.test_desk_web import desk_config, real_state

        self.assertIsNotNone(control.control("project.clean_names"))
        with TemporaryDirectory() as tmp:
            state = real_state(tmp)
            run(state.link.store.start())
            notes = []

            async def send_note(text):
                notes.append(text)

            actions = DeskActions(desk_config(tmp), state=state, send_note=send_note)
            rows = {row["action"]: row for row in actions.controls()["controls"]}
            self.assertIn("project.clean_names", rows)
            self.assertEqual(rows["project.clean_names"]["where"], "project")

            async def seed():
                await state.link.admin_write("project/app", {
                    "repo": "org/app", "state": "active", "enabled": True,
                    "members": {}, "topics": [], "monitoring": True,
                    "home_coordination": False, "clean_names": True,
                    "home_topic": None})

            run(seed())
            # Turning cleaning off widens what is accepted, so off asks for a second tap;
            # turning it on is the one-tap change.
            off = run(actions.act({"action": "project.clean_names",
                                   "target": "app", "value": "off"}))
            self.assertTrue(off.get("confirm"), off)
            done = run(actions.act({"code": off["confirm"]}))
            self.assertTrue(done.get("ok"), done)
            self.assertTrue(any("CONTROL project.clean_names" in n
                                and "target=app" in n and "value=off" in n
                                for n in notes), notes)
            notes.clear()
            on = run(actions.act({"action": "project.clean_names",
                                  "target": "app", "value": "on"}))
            self.assertTrue(on.get("ok"), on)
            self.assertNotIn("confirm", on)
            self.assertTrue(any("CONTROL project.clean_names" in n
                                and "value=on" in n for n in notes), notes)


class AssignNameTests(BotNameCase):
    """ASSIGN uses the same member resolution and tells the sender the valid names."""

    def test_spellings_store_the_same_member(self):
        for raw in ("Antigravity,", "@antigravity.", "ANTIGRAVITY"):
            with self.subTest(raw=raw), TemporaryDirectory() as tmp:
                self.start_swarm(tmp, topics=(
                    (T1, "Build 1067", (work_link(assignees=()),)),
                    (T2, "Other work", ())))
                self.coordinator_lines(f"ASSIGN: {raw} #1067 as developer")
                self.assertEqual(self.assignees(), ["Antigravity"],
                                 f"{raw!r} was not stored as the member")

    def test_the_switch_off_keeps_the_old_assign_parse(self):
        from swarmly.state import keys as K
        with TemporaryDirectory() as tmp:
            self.start_swarm(tmp, topics=(
                (T1, "Build 1067", (work_link(assignees=()),)),
                (T2, "Other work", ())))
            store = self.channels["Claudebot"].state_link.store

            async def turn_off():
                record = dict(store.read(K.project("app")) or {})
                record["clean_names"] = False
                await store.write(K.project("app"), record)
                await store.refresh()
                for ch in self.channels.values():
                    await ch.state_link.store.refresh()
                    ch._rebuild_router()

            run(turn_off())
            for raw in ("Antigravity,", "@antigravity."):
                with self.subTest(raw=raw):
                    self.coordinator_lines(f"ASSIGN: {raw} #1067 as developer")
                    self.assertEqual(self.assignees(), [],
                                     f"switched-off project cleaned {raw!r} into a member")

    def test_an_unknown_name_lists_the_members(self):
        with TemporaryDirectory() as tmp:
            self.start_swarm(tmp, topics=(
                (T1, "Build 1067", (work_link(assignees=()),)),
                (T2, "Other work", ())))
            self.coordinator_lines("ASSIGN: @Nobody, #1067 as developer")
            self.assertEqual(self.assignees(), [], "an unknown name was stored")
            notice = self.notices()
            for member in ("Antigravity", "Codex", "Hermes", "Claudebot"):
                self.assertIn(member, notice,
                              f"valid member {member} missing from the refusal")


class PlanNameTests(PlanCase):
    """PLAN item lines clean the developer to the project member."""

    def test_a_plan_item_with_comma_stores_the_member(self):
        self.make_channel("Hermes")
        self.make_channel("Codex")

        async def go():
            store = await self.seed(approvals=[(REPO, 101)])
            await self.send_lines(
                "Codex",
                "PLAN: #101\n#101 @Antigravity, as developer effort high",
                thread_id=TOPIC, message_id=10)
            plan = store.read(plan_key(REPO, 101)) or {}
            items = plan.get("items") or ()
            self.assertEqual([it.get("agent") for it in items], ["Antigravity"], plan)
            posted = "\n".join(str(row.get("text") or "")
                              for row in self.channels["Codex"].bot.sent)
            self.assertIn("@Antigravity ", posted)

        run(go())

    def test_a_plan_item_with_an_unknown_agent_is_refused_with_the_members(self):
        self.make_channel("Hermes")
        self.make_channel("Codex")

        async def go():
            store = await self.seed(approvals=[(REPO, 102)])
            await self.send_lines(
                "Codex",
                "PLAN: #102\n#102 @Nobody, as developer effort high",
                thread_id=TOPIC, message_id=11)
            self.assertIsNone(store.read(plan_key(REPO, 102)),
                              "a plan naming an unknown bot was stored")
            notice = "\n".join(self.sent_texts("Codex"))
            for member in ("Antigravity", "Codex", "Hermes", "Reasonix"):
                self.assertIn(member, notice,
                              f"valid member {member} missing from the refusal")

        run(go())

    def test_the_switch_off_keeps_the_old_plan_parse(self):
        from swarmly.state import keys as K
        self.make_channel("Hermes")
        self.make_channel("Codex")

        async def go():
            store = await self.seed(approvals=[(REPO, 101), (REPO, 102)])
            record = dict(store.read(K.project("app")) or {})
            record["clean_names"] = False
            await store.write(K.project("app"), record)
            await store.refresh()
            for ch in self.channels.values():
                await ch.state_link.store.refresh()
                ch._rebuild_router()
            await self.send_lines(
                "Codex",
                "PLAN: #101\n#101 @Antigravity, as developer effort high",
                thread_id=TOPIC, message_id=12)
            self.assertIsNone(store.read(plan_key(REPO, 101)),
                              "switched-off project parsed a comma plan item")
            await self.send_lines(
                "Codex",
                "PLAN: #102\n#102 @antigravity. as developer effort high",
                thread_id=TOPIC, message_id=13)
            plan = store.read(plan_key(REPO, 102)) or {}
            items = plan.get("items") or ()
            self.assertEqual([it.get("agent") for it in items], ["antigravity."],
                             "switched-off project cleaned the plan agent")

        run(go())

class RepairNameTests(unittest.TestCase):
    """The one-time repair fixes broken debtors in place and closes those that fit nobody."""

    def channel(self, *, clean_names=True):
        config = make_config(
            projects={"app": {"repo": "org/app", "topics": [307], "members": dict(MEMBERS)}},
            peers={"Antigravity": "AntigravityBot", "Codex": "CodexBot"})
        channel = make_channel(config)
        if not clean_names:
            channel.config.projects["app"].clean_names = False
        channel.bot = object()
        channel._rebuild_router()
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        store = ow.OwedStore("Hermes", state_dir=Path(directory.name), clock=lambda: 1000.0)
        channel.owed_store = lambda: store
        channel._test_table = (directory, store)
        channel.topics.remember(GROUP, 307, "work")
        return channel

    def seed(self, channel):
        token = channel.topics.context(GROUP, 307)
        channel._test_table[1].save_all([
            ow.Row(kind="verdict", item="#1", head="abcdef1", debtor="Antigravity,",
                   owes="a review verdict", topic=token, created_at=1000.0, updated_at=1000.0),
            ow.Row(kind="verdict", item="#2", head="abcdef2", debtor="Codex",
                   owes="a QA verdict", topic=token, created_at=1000.0, updated_at=1000.0),
            ow.Row(kind="progress", item="#3", debtor="Ghost,",
                   owes="progress on #3", topic=token, created_at=1000.0, updated_at=1000.0),
            ow.Row(kind="handoff", item="#4", debtor="Antigravity,",
                   owes="an answer", topic=token, key_extra=token,
                   created_at=1000.0, updated_at=1000.0),
            ow.Row(kind="verdict", item="#5", head="abcdef5", debtor="ANTIGRAVITY",
                   owes="a review verdict", topic=token,
                   created_at=1000.0, updated_at=1000.0),
        ])

    def test_repair_fixes_broken_names_closes_unfit_ones_and_is_idempotent(self):
        channel = self.channel()
        self.seed(channel)
        channel.owed_sweep(now=2000.0)
        rows = channel._test_table[1].load()
        by_id = {r.id: r for r in rows}
        # The comma debtor was repaired to the member, keeping its fields.
        self.assertIn("verdict:#1@abcdef1:Antigravity", by_id, sorted(by_id))
        fixed = by_id["verdict:#1@abcdef1:Antigravity"]
        self.assertTrue(fixed.is_open)
        self.assertEqual((fixed.created_at, fixed.updated_at), (1000.0, 1000.0))
        # The old broken row is closed with the reason.
        old = by_id.get("verdict:#1@abcdef1:Antigravity,")
        self.assertIsNotNone(old, "the broken row vanished instead of closing")
        self.assertFalse(old.is_open)
        self.assertIn("Antigravity", old.closed_by)
        # A broken hand-off row is repaired the same way.
        token = channel.topics.context(GROUP, 307)
        self.assertIn("handoff:#4@" + token + ":Antigravity", by_id, sorted(by_id))
        # A name fitting no member is closed with a reason and not reopened.
        ghost = by_id.get("progress:#3@next:Ghost,") or by_id.get("progress:#3:Ghost,")
        self.assertIsNotNone(ghost, sorted(by_id))
        self.assertFalse(ghost.is_open)
        self.assertIn("Ghost", ghost.closed_by)
        self.assertIn("member", ghost.closed_by.lower())
        # A correct line was left exactly alone.
        good = by_id["verdict:#2@abcdef2:Codex"]
        self.assertTrue(good.is_open)
        self.assertEqual(good.updated_at, 1000.0)
        # A case difference is already the same member: no close/reopen churn.
        same = by_id["verdict:#5@abcdef5:ANTIGRAVITY"]
        self.assertTrue(same.is_open)
        self.assertEqual((same.debtor, same.updated_at), ("ANTIGRAVITY", 1000.0))

        before = sorted((r.id, r.state, r.closed_by, r.updated_at, r.debtor)
                        for r in channel._test_table[1].load())
        channel.owed_sweep(now=3000.0)
        after = sorted((r.id, r.state, r.closed_by, r.updated_at, r.debtor)
                       for r in channel._test_table[1].load())
        self.assertEqual(after, before, "the second repair changed rows")

    def test_the_switch_off_skips_the_repair(self):
        channel = self.channel(clean_names=False)
        self.seed(channel)
        channel.owed_sweep(now=2000.0)
        by_id = {r.id: r for r in channel._test_table[1].load()}
        self.assertIn("verdict:#1@abcdef1:Antigravity,", by_id)
        self.assertTrue(by_id["verdict:#1@abcdef1:Antigravity,"].is_open,
                        "a switched-off project repaired the row")


class HandoffNameTests(unittest.TestCase):
    """Hand-offs keep their item when the written name is cleaned, and refuse unknown ones."""

    def channel(self):
        config = make_config(
            projects={"app": {"repo": "org/app", "topics": [307],
                              "members": dict(MEMBERS)}},
            peers={"Antigravity": "AntigravityBot", "Codex": "CodexBot"})
        channel = make_channel(config)
        channel.bot = object()
        channel._rebuild_router()
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        store = ow.OwedStore("Hermes", state_dir=Path(directory.name), clock=lambda: 1000.0)
        channel.owed_store = lambda: store
        channel._test_table = (directory, store)
        channel.topics.remember(GROUP, 307, "work")
        notices = []
        channel._post_notice = lambda text, chat, thread: notices.append((text, chat, thread))
        channel._test_notices = notices
        return channel

    def test_a_cleaned_peer_keeps_its_handoff_item(self):
        channel = self.channel()
        # The config peer key differs in case from the project roster spelling.
        channel._note_owed_handoffs(["antigravity"], GROUP, 307,
                                    items={"antigravity": "#166"})
        rows = channel._test_table[1].load()
        self.assertEqual([(r.debtor, r.item) for r in rows],
                         [("Antigravity", "#166")],
                         "cleaning the peer dropped the hand-off's item")

    def test_an_unknown_peer_is_not_stored_and_the_sender_is_told_the_members(self):
        channel = self.channel()
        channel._note_owed_handoffs(["Ghost,"], GROUP, 307, items={"Ghost,": "#166"})
        self.assertEqual(channel._test_table[1].load(), [],
                         "an unknown hand-off peer opened a row")
        self.assertTrue(channel._test_notices)
        notice = channel._test_notices[0][0]
        self.assertIn("Ghost", notice)
        for member in MEMBERS:
            self.assertIn(member, notice)

class SwitchCommandTests(BotNameCase):
    """The per-project switch follows AGENTS.md §6: command, record and behaviour."""

    def test_the_project_command_switches_cleaning_off_for_one_project(self):
        from swarmly.state import keys as K
        with TemporaryDirectory() as tmp:
            self.start_swarm(tmp, topics=(
                (T1, "Build 1067", (work_link(assignees=()),)),
                (T2, "Other work", ())))
            coord = self.channels["Claudebot"]

            async def go():
                await coord.handle_event(event(
                    "/project clean-names app off", author_id=ADMIN_ID,
                    username="admin", is_bot=False, thread_id=T2, message_id=900))
                for task in list(getattr(coord.state_link, "_tasks", ())):
                    if not task.done():
                        await task
                await coord.state_link.store.refresh()

            run(go())
            self.assertFalse((coord.state_link.store.read(K.project("app")) or {})
                             .get("clean_names"),
                             "the command did not write the project switch")
            # The switched-off project stores the written name, not the member.
            directory = TemporaryDirectory()
            self.addCleanup(directory.cleanup)
            store = ow.OwedStore("Claudebot", state_dir=Path(directory.name),
                                 clock=lambda: 1000.0)
            coord.owed_store = lambda: store
            ev = event("anything", chat_id=GROUP, thread_id=T1, message_id=901)
            coord.apply_wait_lines("WAIT progress #166 from Antigravity,", ev)
            self.assertEqual([r.debtor for r in store.load()], ["Antigravity,"])


if __name__ == "__main__":
    unittest.main()
