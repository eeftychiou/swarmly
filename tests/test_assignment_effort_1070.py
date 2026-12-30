"""Acceptance tests for #1070: per-assignment reasoning effort, up to the admin's maximum.

Every case is driven through the coordinator ASSIGN/PHASE paths, the project command and
dashboard control, a real developer turn, and the #1069 plan flow; without the change the
stored assignment has no effort and the assertions fail.
"""

from __future__ import annotations

import tempfile
import unittest

from swarmly.state import keys as K
from swarmly.telegram import home_coordinator as hc
from swarmly.telegram import webui
from swarmly.telegram.adapters import base as adapter_base
from tests.aio import run
from tests.test_joint_plans_1069 import PlanCase, plan_key
from tests.test_telegram_channel import ADMIN_ID, GROUP, event
from tests.test_topic_open import TopicBot

REPO = "org/app"
HOME, TOPIC = 80, 81


class EffortCase(PlanCase):
    def set_adapter(self, alias, *, kind="claude", effort=None, command=None):
        ch = self.channels[alias]
        ch.config.adapter.type = kind
        ch.config.adapter.effort = effort
        ch.config.adapter.command = command

    async def seed_profile(self, store, alias, *, runtime="claude",
                           default_effort="high", efforts=None):
        if efforts is None:
            efforts = ["low", "medium", "high", "xhigh", "max"]
        target = self.channels.get(alias)
        writer = getattr(getattr(target, "state_link", None), "store", None) or store
        result = await writer.write(K.agent(alias, "profile"), {
            "alias": alias, "handle": f"@{alias}Bot", "runtime": runtime,
            "default_model": "default", "default_effort": default_effort,
            "efforts": list(efforts)})
        if not getattr(result, "applied", True):
            raise AssertionError(f"profile write refused: {getattr(result, 'reason', '')}")
        for ch in self.channels.values():
            await ch.state_link.store.refresh()

    async def assign_lines(self, text, *, message_id=10):
        await self.send_lines("Codex", text, thread_id=TOPIC, message_id=message_id)
        await self.channels["Hermes"].state_link.process_requests()
        await self.drain(self.channels["Hermes"])
        for ch in self.channels.values():
            await ch.state_link.store.refresh()

    def link(self, store, number, tid=TOPIC):
        data = store.read(K.topic(tid)) or {}
        for row in data.get("links") or ():
            if str(row.get("role") or "") == "work" \
                    and str(row.get("ref") or "").endswith(f"/issues/{number}"):
                return row
        return None

    def assignee(self, store, number, agent="Antigravity"):
        link = self.link(store, number) or {}
        for row in link.get("assignees") or ():
            if str(row.get("agent") or "").lower() == agent.lower():
                return row
        return {}

    async def admin_command(self, alias, text, *, thread_id=TOPIC, message_id=20):
        ch = self.channels[alias]
        await ch.handle_event(self.admin(text, thread_id=thread_id,
                                         message_id=message_id))
        await self.drain(ch)
        for other in self.channels.values():
            await other.state_link.store.refresh()

    def notices(self):
        return "\n".join(text for alias in self.channels
                         for text in self.sent_texts(alias))

    def turn_event(self, number, *, text=None):
        return event(text or f"@AntigravityBot: build #{number}.", author_id=202,
                     username="CodexBot", is_bot=True, chat_id=GROUP,
                     thread_id=TOPIC, message_id=700 + int(number) % 100)

    def turn_effort(self, alias, ev):
        fn = getattr(self.channels[alias], "_turn_effort", None)
        if fn is None:
            return None
        return fn(ev)


class AssignmentEffortTests(EffortCase):
    def test_assign_effort_sets_it_and_applies_only_to_that_items_turns(self):
        self.make_channel("Hermes")
        self.make_channel("Codex")
        self.make_channel("Antigravity")

        async def go():
            store = await self.seed(
                approvals=[(REPO, 101), (REPO, 102)],
                links={TOPIC: [self.make_link(101, placement="route"),
                               self.make_link(102, placement="route")]})
            await self.seed_profile(store, "Antigravity")
            self.set_adapter("Antigravity", effort="low")   # default below assignment
            await self.assign_lines(
                "ASSIGN: @Antigravity #101 as developer effort medium", message_id=10)
            row = self.assignee(store, 101)
            self.assertEqual(row.get("effort"), "medium", row)
            # Without an effort part nothing changes: #102 gets no effort, and assigning
            # #101 again without it keeps the existing medium.
            await self.assign_lines(
                "ASSIGN: @Antigravity #102 as developer", message_id=11)
            self.assertFalse(self.assignee(store, 102).get("effort"))
            await self.assign_lines(
                "ASSIGN: @Antigravity #101 as developer", message_id=12)
            self.assertEqual(self.assignee(store, 101).get("effort"), "medium")
            # The item's turn runs at the assigned effort; a different item's turn does not.
            ev = self.turn_event(101)
            self.assertEqual(self.turn_effort("Antigravity", ev), "medium")
            self.assertIsNone(self.turn_effort("Antigravity", self.turn_event(102)))
            self.assertTrue(await self.dev_start(101, thread_id=TOPIC,
                                                 text="@AntigravityBot: build #101."),
                            "the assigned developer turn did not run")
            self.assertEqual(self.adapters["Antigravity"].seen[-1].effort, "medium")
            # Unknown effort syntax is refused and changes nothing.
            await self.assign_lines(
                "ASSIGN: @Antigravity #101 as developer effort huge", message_id=13)
            self.assertEqual(self.assignee(store, 101).get("effort"), "medium")
            self.assertIn("unknown effort", self.notices().lower())
            # Done ends the assignment effort.
            await self.assign_lines("PHASE: #101 done", message_id=14)
            self.assertFalse(self.assignee(store, 101).get("effort"))
            self.assertIsNone(self.turn_effort("Antigravity", ev))

        run(go())

    def test_effort_ends_on_reassignment(self):
        self.make_channel("Hermes")
        self.make_channel("Codex")
        self.make_channel("Antigravity")

        async def go():
            store = await self.seed(
                approvals=[(REPO, 101)],
                links={TOPIC: [self.make_link(101, placement="route")]})
            await self.seed_profile(store, "Antigravity")
            await self.seed_profile(store, "Codex", default_effort="medium")
            await self.assign_lines(
                "ASSIGN: @Antigravity #101 as developer effort high", message_id=10)
            self.assertEqual(self.assignee(store, 101, "Antigravity").get("effort"), "high")
            # Admin unlinks the developer, then the item is reassigned to another bot.
            ch = self.channels["Hermes"]
            reply = await ch.state_link.registry_command(event(
                "/unlink @Antigravity", author_id=ADMIN_ID, username="admin",
                is_bot=False, thread_id=TOPIC, message_id=40))
            await self.drain(ch)
            for one in self.channels.values():
                await one.state_link.store.refresh()
            self.assertIn("Antigravity", str(reply))
            self.assertFalse(any(str(a.get("agent")) == "Antigravity"
                                 for a in (self.link(store, 101) or {}).get("assignees") or ()))
            self.assertIsNone(self.turn_effort("Antigravity", self.turn_event(101)))
            await self.assign_lines(
                "ASSIGN: @Codex #101 as developer effort low", message_id=11)
            self.assertFalse(self.assignee(store, 101, "Antigravity").get("effort"))
            self.assertEqual(self.assignee(store, 101, "Codex").get("effort"), "low")

        run(go())

    def test_effort_in_accepted_plan_applies_when_item_is_assigned(self):
        self.make_channel("Hermes")
        self.make_channel("Codex")
        self.make_channel("Antigravity")

        async def go():
            store = await self.seed(approvals=[(REPO, 201)])
            await self.seed_profile(store, "Antigravity", default_effort="high")
            await self.send_lines(
                "Codex",
                "PLAN: #201\n#201 @Antigravity as developer effort high",
                thread_id=TOPIC, message_id=10)
            self.adapters["Hermes"].replies = ["PLAN OK: #201"]
            await self.beat("Hermes", now=self.clock() + 1)
            await self.beat("Codex", now=self.clock() + 2)
            self.assertEqual((store.read(plan_key(REPO, 201)) or {}).get("status"),
                             "accepted")
            self.assertFalse(self.assignee(store, 201).get("effort"))
            # Assigning the plan item without repeating the effort applies the plan's effort.
            await self.assign_lines(
                "ASSIGN: @Antigravity #201 as developer", message_id=11)
            row = self.assignee(store, 201)
            self.assertEqual(row.get("effort"), "high", row)

        run(go())

    def test_plan_effort_does_not_leak_to_another_profiled_bot(self):
        self.make_channel("Hermes")
        self.make_channel("Codex")
        self.make_channel("Antigravity")

        async def go():
            store = await self.seed(approvals=[(REPO, 202), (REPO, 203)])
            await self.seed_profile(store, "Antigravity", default_effort="medium")
            await self.seed_profile(store, "Codex", default_effort="low")
            # A plan naming Codex as developer with effort high.
            await self.send_lines(
                "Codex",
                "PLAN: #202\n#202 @Codex as developer effort high",
                thread_id=TOPIC, message_id=10)
            self.adapters["Hermes"].replies = ["PLAN OK: #202"]
            await self.beat("Hermes", now=self.clock() + 1)
            await self.beat("Codex", now=self.clock() + 2)
            self.assertEqual((store.read(plan_key(REPO, 202)) or {}).get("status"),
                             "accepted")
            # Assigning the item to another profiled bot without an effort must not pick
            # up Codex's planned high just because both profiles exist. The assignment is
            # written by link id, so the #1069 plan-agent check does not filter it first
            # and the registry's own plan effort lookup is what runs.
            link_id = str((self.link(store, 202) or {}).get("id") or "")
            self.assertTrue(link_id, "the accepted plan did not link #202")
            await self.assign_lines(
                f"ASSIGN: @Antigravity {link_id} as developer", message_id=11)
            row = self.assignee(store, 202, "Antigravity")
            self.assertEqual(row.get("agent"), "Antigravity", row)
            self.assertFalse(row.get("effort"), row)
            self.assertFalse(row.get("effort_note"), row)
            self.assertIsNone(self.turn_effort("Antigravity", self.turn_event(202)))
            # The same bot named by alias in the plan and by its Telegram handle in the
            # assignment still matches through its published profile.
            await self.send_lines(
                "Codex",
                "PLAN: #203\n#203 @Codex as developer effort medium",
                thread_id=TOPIC, message_id=20)
            self.adapters["Hermes"].replies = ["PLAN OK: #203"]
            await self.beat("Hermes", now=self.clock() + 3)
            await self.beat("Codex", now=self.clock() + 4)
            self.assertEqual((store.read(plan_key(REPO, 203)) or {}).get("status"),
                             "accepted")
            # Beating republishes Codex's profile from its own adapter; seed it again so
            # it keeps the handle and the supported effort levels checked here.
            await self.seed_profile(store, "Codex", default_effort="high")
            await self.assign_lines(
                "ASSIGN: @CodexBot #203 as developer", message_id=21)
            codex_row = self.assignee(store, 203, "Codex")
            self.assertEqual(codex_row.get("agent"), "Codex", codex_row)
            self.assertEqual(codex_row.get("effort"), "medium", codex_row)

        run(go())


class MaxEffortTests(EffortCase):
    def test_project_max_by_command_lowers_above_max_and_tells_the_coordinator(self):
        self.make_channel("Hermes")
        self.make_channel("Codex")
        self.make_channel("Antigravity")

        async def go():
            store = await self.seed(
                approvals=[(REPO, 301)],
                links={TOPIC: [self.make_link(301, placement="route")]})
            await self.seed_profile(store, "Antigravity", default_effort="high")
            await self.admin_command("Hermes", "/project effort-max app medium",
                                     thread_id=HOME, message_id=20)
            record = store.read(K.project("app")) or {}
            self.assertEqual(record.get("effort_max"), "medium", record)
            shown = await self.channels["Hermes"].handle_event(self.admin(
                "/project list", thread_id=HOME, message_id=21))
            await self.drain(self.channels["Hermes"])
            self.assertIn("effort_max=medium", str(shown))
            await self.assign_lines(
                "ASSIGN: @Antigravity #301 as developer effort high", message_id=10)
            row = self.assignee(store, 301)
            self.assertEqual(row.get("effort"), "medium", row)
            self.assertIn("lowered", self.notices().lower())
            self.assertIn("medium", self.notices().lower())
            # The same setter the dashboard CONTROL note reaches, and the show/clear command.
            home = self.channels["Hermes"]
            shown = await home.handle_event(self.admin(
                "/project effort-max app", thread_id=HOME, message_id=22))
            await self.drain(home)
            self.assertIn("medium", str(shown))
            direct = await home._run_control(
                "project.effort_max", "app", value="low")
            self.assertIn("low", str(direct))
            await self.drain(home)
            self.assertEqual((store.read(K.project("app")) or {}).get("effort_max"), "low")
            await self.admin_command("Hermes", "/project effort-max app clear",
                                     thread_id=240 or 23)
            self.assertFalse((store.read(K.project("app")) or {}).get("effort_max"))
            accepted = home._run_control_now(
                "project.effort_max", "high", target="app")
            self.assertIn("accepted", str(accepted))
            await self.drain(home)
            self.assertEqual((store.read(K.project("app")) or {}).get("effort_max"), "high")

        run(go())

    def test_until_max_is_set_effort_is_capped_at_the_bots_current_effort(self):
        self.make_channel("Hermes")
        self.make_channel("Codex")
        self.make_channel("Antigravity")

        async def go():
            store = await self.seed(
                approvals=[(REPO, 302), (REPO, 303)],
                links={TOPIC: [self.make_link(302, placement="route"),
                               self.make_link(303, placement="route")]})
            await self.seed_profile(store, "Antigravity", default_effort="high")
            await self.assign_lines(
                "ASSIGN: @Antigravity #302 as developer effort max", message_id=10)
            row = self.assignee(store, 302)
            self.assertEqual(row.get("effort"), "high", row)
            self.assertIn("current effort", self.notices().lower())
            # A lower level is allowed while the maximum is unset.
            await self.assign_lines(
                "ASSIGN: @Antigravity #303 as developer effort medium", message_id=11)
            self.assertEqual(self.assignee(store, 303).get("effort"), "medium")

        run(go())

    def test_dashboard_control_exists_and_writes_the_same_control_line(self):
        from swarmly.telegram import control
        from swarmly.telegram.desk.actions import DeskActions
        from tests.test_desk_web import desk_config, real_state

        self.assertIsNotNone(control.control("project.effort_max"))

        async def go():
            with tempfile.TemporaryDirectory() as tmp:
                state = real_state(tmp)
                await state.link.store.start()
                notes = []

                async def send_note(text):
                    notes.append(text)

                actions = DeskActions(desk_config(tmp), state=state, send_note=send_note)
                rows = {row["action"]: row for row in actions.controls()["controls"]}
                self.assertIn("project.effort_max", rows)
                self.assertEqual(rows["project.effort_max"]["where"], "project")
                await state.link.admin_write("project/app", {
                    "repo": REPO, "state": "active", "enabled": True, "members": {},
                    "topics": [], "monitoring": True, "home_coordination": False,
                    "home_topic": None, "effort_max": ""})
                first = await actions.act({"action": "project.effort_max",
                                           "target": "app", "value": "medium"})
                self.assertTrue(first.get("confirm"), first)
                done = await actions.act({"code": first["confirm"]})
                self.assertTrue(done.get("ok"), done)
                self.assertTrue(any("CONTROL project.effort_max" in n
                                    and "target=app" in n and "value=medium" in n
                                    for n in notes), notes)
                cleared = await actions.act({"action": "project.effort_max",
                                             "target": "app", "value": "clear"})
                self.assertTrue(cleared.get("confirm"), cleared)
                done = await actions.act({"code": cleared["confirm"]})
                self.assertTrue(done.get("ok"), done)
                self.assertTrue(any("CONTROL project.effort_max" in n
                                    and "value=clear" in n for n in notes), notes)

        run(go())

    def test_project_max_config_default_and_validation(self):
        from swarmly.telegram.config import ConfigError
        from tests.test_telegram_channel import make_config
        cfg = make_config(projects={"app": {
            "repo": REPO, "cwd": ".", "topics": [TOPIC], "effort_max": "Medium"}})
        self.assertEqual(getattr(cfg.projects["app"], "effort_max", ""), "medium")
        with self.assertRaises(ConfigError):
            make_config(projects={"app": {
                "repo": REPO, "cwd": ".", "topics": [TOPIC],
                "effort_max": "huge"}})

    def test_adapter_rounding_never_goes_above_the_maximum(self):
        self.make_channel("Hermes")
        self.make_channel("Codex")
        self.make_channel("Antigravity")

        async def go():
            store = await self.seed(
                approvals=[(REPO, 401), (REPO, 402), (REPO, 403)],
                links={TOPIC: [self.make_link(401, placement="route"),
                               self.make_link(402, placement="route"),
                               self.make_link(403, placement="route")]})
            # dsh maps medium/high to high and xhigh/max to max: with max medium, only low
            # can run below the cap.
            await self.seed_profile(store, "Antigravity", runtime="dsh",
                                    default_effort="xhigh",
                                    efforts=["low", "medium", "high", "xhigh", "max"])
            self.set_adapter("Antigravity", kind="dsh", effort=None)
            await self.admin_command("Hermes", "/project effort-max app medium",
                                     thread_id=HOME, message_id=20)
            await self.assign_lines(
                "ASSIGN: @Antigravity #401 as developer effort medium", message_id=10)
            row = self.assignee(store, 401)
            self.assertEqual(row.get("effort"), "low", row)
            self.assertEqual(self.turn_effort("Antigravity", self.turn_event(401)),
                             "low")
            self.assertIn("rounds", self.notices().lower())
            self.assertIn("low", self.notices().lower())
            # Lowering the project maximum later still clamps an existing assignment's turn.
            await self.admin_command("Hermes", "/project effort-max app max",
                                     thread_id=HOME, message_id=24)
            await self.assign_lines(
                "ASSIGN: @Antigravity #402 as developer effort high", message_id=12)
            self.assertEqual(self.assignee(store, 402).get("effort"), "high")
            await self.admin_command("Hermes", "/project effort-max app medium",
                                     thread_id=HOME, message_id=25)
            self.assertEqual(self.turn_effort("Antigravity", self.turn_event(402)),
                             "low")
            # A level the adapter does not support (Codex has no max) is lowered too.
            await self.seed_profile(store, "Codex", runtime="codex",
                                    default_effort="high",
                                    efforts=["low", "medium", "high", "xhigh"])
            self.set_adapter("Codex", kind="codex", effort=None)
            await self.admin_command("Hermes", "/project effort-max app max",
                                     thread_id=HOME, message_id=21)
            await self.assign_lines(
                "ASSIGN: @Codex #403 as developer effort max", message_id=11)
            codex_row = self.assignee(store, 403, "Codex")
            self.assertEqual(codex_row.get("effort"), "xhigh", codex_row)

        run(go())


class PrecedenceAndDisplayTests(EffortCase):
    def test_admin_reasoning_choice_in_topic_always_wins(self):
        self.make_channel("Hermes")
        self.make_channel("Codex")
        self.make_channel("Antigravity")

        async def go():
            store = await self.seed(
                approvals=[(REPO, 501)],
                links={TOPIC: [self.make_link(501, placement="route")]})
            await self.seed_profile(store, "Antigravity", default_effort="high")
            self.set_adapter("Antigravity", effort="low")
            await self.assign_lines(
                "ASSIGN: @Antigravity #501 as developer effort high", message_id=10)
            self.assertEqual(self.assignee(store, 501).get("effort"), "high")
            # The admin chooses low in this topic: the next turn runs low, not the assignment.
            ev = self.turn_event(501)
            dev = self.channels["Antigravity"]
            await dev.handle_event(self.admin(
                "/reasoning@AntigravityBot low", thread_id=TOPIC, message_id=80))
            await self.drain(dev)
            self.assertEqual(self.turn_effort("Antigravity", ev), "low")
            self.assertTrue(await self.dev_start(501, thread_id=TOPIC,
                                                 text="@AntigravityBot: build #501."))
            self.assertEqual(self.adapters["Antigravity"].seen[-1].effort, "low")

        run(go())

    def test_adapter_without_effort_setting_runs_as_usual_and_says_ignored(self):
        self.make_channel("Hermes")
        self.make_channel("Codex")
        self.make_channel("Antigravity")

        async def go():
            store = await self.seed(
                approvals=[(REPO, 601)],
                links={TOPIC: [self.make_link(601, placement="route")]})
            await self.seed_profile(store, "Antigravity", runtime="echo",
                                    default_effort="default", efforts=[])
            self.set_adapter("Antigravity", kind="echo", effort=None)
            await self.assign_lines(
                "ASSIGN: @Antigravity #601 as developer effort high", message_id=10)
            row = self.assignee(store, 601)
            self.assertFalse(row.get("effort"), row)
            self.assertIn("ignored", str(row.get("effort_note") or "").lower(), row)
            self.assertIn("ignored", self.notices().lower())
            home = self.channels["Hermes"]
            table = hc.render_topic_table(home, home.effective_projects()["app"],
                                          now=self.clock())
            self.assertIn("effort ignored", table)
            ev = self.turn_event(601)
            self.assertIsNone(self.turn_effort("Antigravity", ev))
            self.assertTrue(await self.dev_start(601, thread_id=TOPIC,
                                                 text="@AntigravityBot: build #601."),
                            "an adapter without effort did not run as usual")
            self.assertIsNone(self.adapters["Antigravity"].seen[-1].effort)

        run(go())

    def test_effort_is_visible_with_assignment_in_topic_table_and_dashboard(self):
        self.make_channel("Hermes")
        self.make_channel("Codex")
        self.make_channel("Antigravity")

        async def go():
            store = await self.seed(
                approvals=[(REPO, 701)],
                links={TOPIC: [self.make_link(701, placement="route")]})
            await self.seed_profile(store, "Antigravity", default_effort="high")
            await self.assign_lines(
                "ASSIGN: @Antigravity #701 as developer effort medium", message_id=10)
            self.assertEqual(self.assignee(store, 701).get("effort"), "medium")
            home = self.channels["Hermes"]
            project = home.effective_projects()["app"]
            table = hc.render_topic_table(home, project, now=self.clock())
            self.assertIn("effort medium", table)
            record = store.read(K.topic(TOPIC)) or {}
            cards = webui.link_cards(record.get("links") or (), now=self.clock(),
                                     stall_seconds=100000)
            work = next(card for card in cards if card.get("role") == "work")
            self.assertEqual((work.get("assignees") or [{}])[0].get("effort"), "medium",
                             work)
            public = webui._public_project({
                "key": "app", "repo": REPO, "state": "active", "enabled": True,
                "members": {}, "monitoring": True, "home_coordination": True,
                "home_topic": HOME, "effort_max": "medium"})
            self.assertEqual(public.get("effort_max"), "medium")

        run(go())


if __name__ == "__main__":
    unittest.main()
