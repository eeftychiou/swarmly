"""Acceptance tests for #1095: PR placement follows its issue, home moves with ROUTE (switch)."""

from __future__ import annotations

import tempfile
import unittest

from swarmly.state import approvals as approvals_mod
from swarmly.state import keys as K
from swarmly.state.records import Assignment, Link, now_iso
from swarmly.state.links import LinkLine
from swarmly.telegram.owed import Row
from tests.aio import run
from tests.test_joint_plans_1069 import PlanCase, REPO, HOME, TOPIC, TOPIC2
from tests.test_telegram_channel import ADMIN_ID, GROUP, event

ISSUE = 1095
PR = 1195
ISSUE_URL = f"https://github.com/{REPO}/issues/{ISSUE}"
PR_URL = f"https://github.com/{REPO}/pull/{PR}"


def issue_link(*, placement="route", assignees=("Antigravity",), phase="review"):
    stamp = now_iso()
    return Link(
        id="L1", provider="github", kind="issue", ref=ISSUE_URL, role="work",
        title=f"#{ISSUE} Placement test", status="open", phase=phase, phase_at=stamp,
        assignees=[Assignment(agent=a, role="developer", assigned_by="admin:1",
                              assigned_at=stamp) for a in assignees],
        added_by="admin:1", added_at=stamp, updated_by="admin:1", updated_at=stamp,
        placement=placement,
    )


def pr_link(*, issue=ISSUE_URL, added_by="github", placement=""):
    stamp = now_iso()
    link = Link(
        id="L2", provider="github", kind="pr", ref=PR_URL, role="work",
        title=f"PR #{PR}", issue=issue, status="open", phase="development",
        phase_at=stamp, added_by=added_by, added_at=stamp, updated_by=added_by,
        updated_at=stamp,
    )
    if placement:
        link.placement = placement
    return link


class FakeMetaClient:
    def __init__(self, *, author="efty-swarm-bot", body=""):
        self.author = author
        self.body = body

    def item_meta(self, repo, number):
        if int(number) != PR:
            return None
        return {"author": self.author, "body": self.body,
                "created_at": "2026-12-30T00:00:00Z", "is_pr": True}


class PrPlacementCase(PlanCase):
    def channels_for(self):
        for alias in ("Hermes", "Codex", "Reasonix", "Antigravity"):
            self.make_channel(alias)

    async def seed_case(self, *, approval_for_pr=True, links=None, owed=()):
        store = await self.seed(
            approvals=[(REPO, ISSUE)] + ([(REPO, PR)] if approval_for_pr else []),
            links=links if links is not None else {TOPIC: [issue_link(), pr_link()]},
            home_coordination=True)
        if owed:
            self.channels["Hermes"].owed_store().save_all(list(owed))
        return store

    def topic_links(self, store, tid, ref):
        data = store.read(K.topic(tid)) or {}
        out = []
        for link in data.get("links") or []:
            if not isinstance(link, dict):
                continue
            if str(link.get("ref") or "") != ref:
                continue
            out.append(link)
        return out

    def open_work_topics(self, store, ref):
        out = []
        for key in store.keys("topic/"):
            place = K.topic_of(key)
            if place is None or place[1] is not None:
                continue
            tid = place[0]
            for link in self.topic_links(store, tid, ref):
                if str(link.get("role") or "") == "work" \
                        and str(link.get("status") or "open") == "open":
                    out.append(tid)
        return out

    async def post_upgrade_approvals(self, store, *items):
        """Snapshot marker so an open work link alone no longer counts as approved."""
        await store.write(K.APPROVAL_LEGACY, {
            "items": [f"{REPO}#{int(number)}" for number in items]})
        await store.refresh()

    async def route_reply(self, line):
        hermes = self.channels["Hermes"]
        self.adapters["Hermes"].replies = [line]
        await hermes.handle_event(self.admin("route this item", thread_id=HOME,
                                             message_id=700))
        await self.drain(hermes)


class PrInheritsPlacementTests(PrPlacementCase):
    def test_pr_with_only_its_topic_link_starts_where_home_placed_its_issue(self):
        self.channels_for()

        async def go():
            store = await self.seed_case()
            started = await self.dev_start(PR, thread_id=TOPIC)
            self.assertTrue(started,
                            f"the PR was refused: {self.sent_texts('Antigravity')}")
            self.assertFalse(any("not placed" in text
                                 for text in self.sent_texts("Antigravity")),
                             self.sent_texts("Antigravity"))
            self.assertIsNotNone(store.read(K.build(REPO, PR)))

        run(go())

    def test_pr_without_its_own_approval_uses_the_approved_issue(self):
        self.channels_for()

        async def go():
            store = await self.seed_case(approval_for_pr=False)
            await self.post_upgrade_approvals(store, ISSUE)
            started = await self.dev_start(PR, thread_id=TOPIC)
            self.assertTrue(started,
                            f"the PR was refused: {self.sent_texts('Antigravity')}")
            self.assertIsNotNone(store.read(K.build(REPO, PR)))
            self.assertTrue(approvals_mod.is_approved(store, REPO, PR))
            approval = approvals_mod.approval_record(store, REPO, PR)
            self.assertEqual(approval.get("source"), "inherited")
            self.assertEqual(approval.get("inherited_from"), f"{REPO}#{ISSUE}")

        run(go())

    def test_outsider_pr_does_not_inherit_placement_or_approval_from_its_text(self):
        self.channels_for()

        async def go():
            store = await self.seed_case(approval_for_pr=False)
            await self.post_upgrade_approvals(store, ISSUE)
            outsider = self.channels["Antigravity"]
            outsider._gh_client = FakeMetaClient(author="stranger",
                                                 body=f"Closes #{ISSUE}")
            # It does not inherit approval from the parent issue through its body text.
            started = await self.dev_start(PR, thread_id=TOPIC)
            self.assertFalse(started, "an outsider PR inherited approval from its text")
            self.assertTrue(any("not approved" in text
                                for text in self.sent_texts("Antigravity")),
                            self.sent_texts("Antigravity"))
            # Even when the admin approves the PR itself, its text gives it no placement.
            await approvals_mod.record_approval(store, REPO, PR, by="admin:1",
                                                source="admin-message")
            await store.refresh()
            started2 = await self.dev_start(PR, thread_id=TOPIC)
            self.assertFalse(started2, "an outsider PR inherited its issue's placement")
            self.assertTrue(any("not placed" in text
                                for text in self.sent_texts("Antigravity")),
                            self.sent_texts("Antigravity"))
            self.assertNotEqual(
                (approvals_mod.approval_record(store, REPO, PR) or {}).get("source"),
                "inherited")

        run(go())

    def test_switch_off_restores_the_old_placement_refusal(self):
        self.channels_for()

        async def go():
            store = await self.seed_case()
            rec = dict(store.read(K.project("app")) or {})
            rec["home_placement"] = False
            await store.write(K.project("app"), rec)
            await store.refresh()
            for ch in self.channels.values():
                ch._rebuild_router()
            started = await self.dev_start(PR, thread_id=TOPIC)
            self.assertFalse(started, "the PR started with the switch off")
            self.assertTrue(any("not placed" in text
                                for text in self.sent_texts("Antigravity")),
                            self.sent_texts("Antigravity"))

        run(go())


class RouteMovesPlacedItemTests(PrPlacementCase):
    def test_home_route_moves_links_phase_developer_pr_and_owed_rows(self):
        self.channels_for()

        async def go():
            store = await self.seed_case(owed=[
                Row(kind="progress", item=f"#{ISSUE}", debtor="Codex",
                    owes=f"progress on #{ISSUE}", topic=f"tg-{TOPIC}")])
            await self.route_reply(f"ROUTE: #{ISSUE} to {TOPIC2} | belongs with billing")
            self.assertEqual(self.open_work_topics(store, ISSUE_URL), [TOPIC2],
                             self.topic_links(store, TOPIC2, ISSUE_URL))
            self.assertEqual(self.open_work_topics(store, PR_URL), [TOPIC2],
                             self.topic_links(store, TOPIC2, PR_URL))
            target = next(link for link in self.topic_links(store, TOPIC2, ISSUE_URL)
                          if link.get("role") == "work")
            self.assertEqual(target.get("phase"), "review")
            self.assertEqual([a.get("agent") for a in target.get("assignees") or []],
                             ["Antigravity"])
            self.assertEqual(target.get("placement"), "route")
            rows = [row for row in self.channels["Hermes"].owed_store().load()
                    if row.item == f"#{ISSUE}" and row.is_open]
            self.assertEqual([row.topic for row in rows], [f"tg-{TOPIC2}"])
            texts = self.sent_texts("Hermes")
            self.assertTrue(any("Moved" in text and "Billing fixes" in text
                                for text in texts), texts)
            self.assertTrue(any("Moved" in text and "Login fixes" in text
                                for text in texts), texts)
            self.assertFalse(approvals_mod.is_waiting(store, REPO, ISSUE))
            self.assertIsNone(store.read(K.route(REPO, ISSUE)))
            self.assertIsNone(store.read(K.route_answer(REPO, ISSUE)))

        run(go())

    def test_home_route_new_moves_a_placed_item_into_a_new_topic(self):
        self.channels_for()

        async def go():
            store = await self.seed_case(owed=[
                Row(kind="progress", item=f"#{ISSUE}", debtor="Codex",
                    owes=f"progress on #{ISSUE}", topic=f"tg-{TOPIC}")])
            await self.route_reply(f"ROUTE: #{ISSUE} new — Billing login | own design")
            self.assertEqual(len(self.channels["Hermes"].bot.created), 1,
                             self.channels["Hermes"].bot.created)
            self.assertIn("Billing login",
                          self.channels["Hermes"].bot.created[0][1])
            opened = self.open_work_topics(store, ISSUE_URL)
            self.assertEqual(len(opened), 1, opened)
            new_tid = opened[0]
            self.assertNotIn(new_tid, (HOME, TOPIC, TOPIC2))
            self.assertEqual(self.open_work_topics(store, PR_URL), [new_tid])
            target = next(link for link in self.topic_links(store, new_tid, ISSUE_URL)
                          if link.get("role") == "work")
            self.assertEqual(target.get("phase"), "review")
            self.assertEqual([a.get("agent") for a in target.get("assignees") or []],
                             ["Antigravity"])
            rows = [row for row in self.channels["Hermes"].owed_store().load()
                    if row.item == f"#{ISSUE}" and row.is_open]
            self.assertEqual([row.topic for row in rows], [f"tg-{new_tid}"])
            texts = self.sent_texts("Hermes")
            self.assertTrue(any("Moved" in text and "Billing login" in text
                                for text in texts), texts)
            self.assertTrue(any("Moved" in text and "Login fixes" in text
                                for text in texts), texts)
            self.assertIsNone(store.read(K.route(REPO, ISSUE)))

        run(go())

    def test_route_to_another_projects_topic_is_refused_with_the_reason(self):
        self.channels_for()

        async def go():
            store = await self.seed_case()
            rec = dict(store.read(K.project("app")) or {})
            rec["topics"] = [HOME, TOPIC]
            rec["topic_members"] = {
                key: value for key, value in (rec.get("topic_members") or {}).items()
                if str(TOPIC2) not in str(key)}
            await store.write(K.project("app"), rec)
            await store.refresh()
            for ch in self.channels.values():
                ch._rebuild_router()
            await self.route_reply(f"ROUTE: #{ISSUE} to {TOPIC2} | elsewhere")
            self.assertEqual(self.open_work_topics(store, ISSUE_URL), [TOPIC],
                             "the item moved to another project's topic")
            self.assertTrue(any("ROUTE skipped" in text
                                and "not in this project" in text
                                for text in self.sent_texts("Hermes")),
                            self.sent_texts("Hermes"))

        run(go())

    def test_switch_off_keeps_the_old_already_in_a_topic_refusal(self):
        self.channels_for()

        async def go():
            store = await self.seed_case()
            rec = dict(store.read(K.project("app")) or {})
            rec["home_placement"] = False
            await store.write(K.project("app"), rec)
            await store.refresh()
            for ch in self.channels.values():
                ch._rebuild_router()
            await self.route_reply(f"ROUTE: #{ISSUE} to {TOPIC2} | belongs with billing")
            self.assertEqual(self.open_work_topics(store, ISSUE_URL), [TOPIC])
            self.assertTrue(any("ROUTE skipped" in text and "already in a topic" in text
                                for text in self.sent_texts("Hermes")),
                            self.sent_texts("Hermes"))

        run(go())


class HomeRequestPreservedTests(PrPlacementCase):
    def test_a_linked_but_unplaced_pr_keeps_its_request_to_home(self):
        self.channels_for()

        async def go():
            store = await self.seed_case(
                links={TOPIC: [issue_link(),
                               pr_link(issue="", added_by="admin:1")]},
                approval_for_pr=True)
            hermes = self.channels["Hermes"]
            why = await hermes._redirect_unplaced_link(
                GROUP, TOPIC, LinkLine(ref=PR_URL, role="work", title=f"PR #{PR}"),
                by="Codex")
            self.assertTrue(why, "the unplaced LINK was not refused")
            self.assertIsInstance(store.read(K.waiting(REPO, PR)), dict)
            self.assertIsInstance(store.read(K.route(REPO, PR)), dict)
            await hermes._recover_waiting_issues()
            self.assertIsInstance(store.read(K.waiting(REPO, PR)), dict,
                                  "the waiting mark was deleted")
            self.assertIsInstance(store.read(K.route(REPO, PR)), dict,
                                  "the request to home was deleted")

        run(go())


if __name__ == "__main__":      # pragma: no cover
    unittest.main()


class SwitchWiringTests(PrPlacementCase):
    def test_command_sets_the_switch_and_project_list_shows_it(self):
        self.channels_for()

        async def go():
            await self.seed_case()
            hermes = self.channels["Hermes"]
            reply = await hermes._handle_project(event(
                "/project home-placement app off", author_id=ADMIN_ID,
                username="admin", is_bot=False, thread_id=HOME, message_id=901))
            self.assertIn("off", str(reply).lower(), reply)
            await hermes.state_link.store.refresh()
            rec = hermes.state_link.store.read(K.project("app")) or {}
            self.assertIs(rec.get("home_placement"), False)
            listed = await hermes._handle_project(event(
                "/project list", author_id=ADMIN_ID, username="admin", is_bot=False,
                thread_id=HOME, message_id=902))
            self.assertIn("home_placement=off", listed)
            await self.drain(hermes)
            self.assertTrue(any(
                "CONTROL project.home_placement" in row["text"]
                and "target=app" in row["text"] and "value=off" in row["text"]
                for row in hermes._test_sender.sent),
                hermes._test_sender.sent)

        run(go())

    def test_dashboard_control_exists_and_writes_the_same_control_line(self):
        from swarmly.telegram import authority, control
        from swarmly.telegram.desk.actions import DeskActions
        from tests.test_desk_web import desk_config, real_state
        self.assertIsNotNone(control.control("project.home_placement"))
        self.assertEqual(authority.tier_of("project.home_placement"),
                         authority.Tier.TUNE)

        async def go():
            with tempfile.TemporaryDirectory() as tmp:
                state = real_state(tmp)
                await state.link.store.start()
                notes = []

                async def send_note(text):
                    notes.append(text)

                actions = DeskActions(desk_config(tmp), state=state,
                                      send_note=send_note)
                rows = {row["action"]: row for row in actions.controls()["controls"]}
                self.assertIn("project.home_placement", rows)
                self.assertEqual(rows["project.home_placement"]["where"], "project")
                await state.link.admin_write("project/app", {
                    "repo": REPO, "state": "active", "enabled": True, "members": {},
                    "topics": [], "monitoring": True, "home_coordination": True,
                    "home_placement": True, "home_topic": None})
                off = await actions.act({"action": "project.home_placement",
                                         "target": "app", "value": "off"})
                self.assertTrue(off.get("ok"), off)
                self.assertNotIn("confirm", off)
                self.assertTrue(any("CONTROL project.home_placement" in n
                                    and "target=app" in n and "value=off" in n
                                    for n in notes), notes)
                notes.clear()
                on = await actions.act({"action": "project.home_placement",
                                        "target": "app", "value": "on"})
                self.assertTrue(on.get("confirm"), on)
                done = await actions.act({"code": on["confirm"]})
                self.assertTrue(done.get("ok"), done)
                self.assertTrue(any("CONTROL project.home_placement" in n
                                    and "value=on" in n for n in notes), notes)

        run(go())
