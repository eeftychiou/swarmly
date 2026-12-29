"""Acceptance tests for #1020 (slice 2 of #1018): the approval card shows the chosen topic,
the reason and a Move button.

Driven through the channel's card, beat and store paths; the parent run fails on assertions
about the card text, buttons and link reason.
"""

from __future__ import annotations

import unittest

from swarmly.state import approvals as approvals_mod
from swarmly.state import keys as K
from swarmly.state.records import Topic
from swarmly.telegram import topic_cards as cards_mod
from swarmly.telegram.topic_open import topic_link
from tests.aio import run
from tests.test_home_coordinator_983 import (GROUP, HOME, ISSUE, REPO, TOPIC, HomeCase,
                                             TokenScripted)
from tests.test_topic_cards import flatten

STAMP = "2026-12-25T00:00:00Z"


def _button(markup, needle):
    for label, data in flatten(markup):
        if needle.lower() in str(label).lower():
            return data
    return None


class ApprovalCardTopicTests(HomeCase):
    async def _ready(self, home, *, topics=((HOME, "Home"), (TOPIC, "Login fixes"))):
        store = home.state_link.store
        await store.claim_lease(10 ** 6)
        await self.seed_project(store)
        await store.refresh()
        for tid, title in topics:
            await store.write(K.topic(tid), Topic(
                topic_id=tid, chat_id=GROUP, title=title, status="open",
                opened_by="admin", opened_at=STAMP, last_activity=STAMP,
                links=[]).to_dict())
        await store.refresh()
        home._rebuild_router()
        return store

    async def _add_topic(self, home, tid, title):
        store = home.state_link.store
        rec = dict(store.read(K.project("app")) or {})
        pairs = list(rec.get("topics") or [])
        if tid not in pairs:
            pairs.append(tid)
        rec["topics"] = pairs
        await store.write(K.project("app"), rec)
        await store.write(K.topic(tid), Topic(
            topic_id=tid, chat_id=GROUP, title=title, status="open",
            opened_by="admin", opened_at=STAMP, last_activity=STAMP,
            links=[]).to_dict())
        await store.refresh()
        home._rebuild_router()

    async def _post_card(self, home, items=None):
        project = home.effective_projects()["app"]
        items = list(items or [f"#{ISSUE} Fix login (issue)"])
        await home.post_monitoring_card(
            project=project, kind=cards_mod.APPROVAL, items=items,
            text="New GitHub items in app need approval.", repo=REPO,
            chat_id=GROUP, thread_id=HOME)
        self.assertTrue(home.bot.sent, "no approval card was posted")
        return home.bot.sent[-1]["reply_markup"]

    def _approval_card(self, home):
        cards = [c for c in home._topic_cards.values()
                 if c.kind == cards_mod.APPROVAL]
        self.assertTrue(cards, "no approval card in local state")
        return cards[-1]

    def _link_rows(self, home, number=ISSUE):
        store = home.state_link.store
        out = []
        for key in store.keys("topic/"):
            place = K.topic_of(key)
            if place is None or place[1] is not None:
                continue
            data = store.read(key) or {}
            for link in data.get("links") or []:
                if link.get("role") == "work" \
                        and (link.get("status") or "open") == "open" \
                        and str(link.get("ref") or "").endswith(f"/issues/{number}"):
                    out.append((place[0], dict(link)))
        return out

    def test_approval_card_shows_choosing_then_new_topic_link_reason_and_title_once(self):
        adapter = TokenScripted(
            f"ROUTE: #{ISSUE} new — #{ISSUE} Billing login | needs its own design")
        home = self.make_channel("Hermes", adapter=adapter)
        self.start(home)

        async def go():
            store = await self._ready(home)
            buttons = await self._post_card(home)
            approve = _button(buttons, f"Approve #{ISSUE}")
            self.assertIsNotNone(approve)
            await home.handle_topic_card_press(approve, self.admin_id())
            await self.drain(home)
            self.assertTrue(home.bot.edits, "the approval card was not edited")
            self.assertIn("home coordinator is choosing a topic",
                          home.bot.edits[-1]["text"])
            self.assertTrue(approvals_mod.is_waiting(store, REPO, ISSUE))
            self.assertEqual(home.bot.created, [], "a topic opened before the route")

            self.clock.t += 61
            await home.state_link.beat(now=self.clock())
            await self.drain(home)
            links = self._link_rows(home)
            self.assertEqual(len(links), 1, links)
            tid, link = links[0]
            self.assertNotIn(tid, (HOME, TOPIC))
            card_text = home.bot.edits[-1]["text"]
            self.assertIn(topic_link(GROUP, tid), card_text,
                          "the card does not show the new topic as a link")
            self.assertIn("needs its own design", card_text,
                          "the card does not show the reason")
            self.assertIn("Billing login", card_text)
            self.assertEqual(link.get("reason"), "needs its own design",
                             "the reason is not stored on the issue's link")
            names = [name for _chat, name in home.bot.created]
            self.assertEqual(len(names), 1, names)
            self.assertEqual(names[0].count(f"#{ISSUE}"), 1,
                             f"the issue number appears twice in {names[0]!r}")
            self.assertIn(f"#{ISSUE} Billing login", names[0])

        run(go())

    def test_approval_card_shows_existing_topic_link_and_reason(self):
        adapter = TokenScripted(
            f"ROUTE: #{ISSUE} to {TOPIC} | back to the reported topic")
        home = self.make_channel("Hermes", adapter=adapter)
        self.start(home)

        async def go():
            await self._ready(home)
            buttons = await self._post_card(home)
            approve = _button(buttons, f"Approve #{ISSUE}")
            await home.handle_topic_card_press(approve, self.admin_id())
            await self.drain(home)
            self.assertIn("home coordinator is choosing a topic",
                          home.bot.edits[-1]["text"])
            self.clock.t += 61
            await home.state_link.beat(now=self.clock())
            await self.drain(home)
            card_text = home.bot.edits[-1]["text"]
            self.assertIn(topic_link(GROUP, TOPIC), card_text)
            self.assertIn("Login fixes", card_text)
            self.assertIn("back to the reported topic", card_text)
            links = self._link_rows(home)
            self.assertEqual([tid for tid, _link in links], [TOPIC])
            self.assertEqual(links[0][1].get("reason"), "back to the reported topic")

        run(go())

    def test_multi_issue_card_shows_each_items_own_result(self):
        adapter = TokenScripted(
            f"ROUTE: #{ISSUE} to {TOPIC} | back to the reported topic\n"
            f"ROUTE: #13 new — Second work | own design")
        home = self.make_channel("Hermes", adapter=adapter)
        self.start(home)

        async def go():
            await self._ready(home)
            buttons = await self._post_card(
                home, items=[f"#{ISSUE} Fix login (issue)", "#13 Second (issue)"])
            await home.handle_topic_card_press(
                _button(buttons, f"Approve #{ISSUE}"), self.admin_id())
            await self.drain(home)
            await home.handle_topic_card_press(
                _button(home.bot.edits[-1]["reply_markup"], "Approve #13"),
                self.admin_id())
            await self.drain(home)
            self.clock.t += 61
            await home.state_link.beat(now=self.clock())
            await self.drain(home)
            card_text = home.bot.edits[-1]["text"]
            self.assertIn(topic_link(GROUP, TOPIC), card_text)
            self.assertIn("back to the reported topic", card_text)
            new_links = self._link_rows(home, 13)
            self.assertEqual(len(new_links), 1, new_links)
            new_tid, new_link = new_links[0]
            self.assertIn(topic_link(GROUP, new_tid), card_text)
            self.assertIn("own design", card_text)
            self.assertEqual(new_link.get("reason"), "own design")
            rows = flatten(home.bot.edits[-1]["reply_markup"])
            labels = [label for label, _data in rows]
            self.assertTrue(any(f"Move #{ISSUE}" in label for label in labels), labels)
            self.assertTrue(any("Move #13" in label for label in labels), labels)

        run(go())

    def test_timeout_fallback_card_says_code_opened_the_topic(self):
        home = self.make_channel(
            "Hermes", adapter=TokenScripted("NO_REPLY", "NO_REPLY"))
        self.start(home)

        async def go():
            await self._ready(home)
            buttons = await self._post_card(home)
            await home.handle_topic_card_press(
                _button(buttons, f"Approve #{ISSUE}"), self.admin_id())
            await self.drain(home)
            self.assertIn("home coordinator is choosing a topic",
                          home.bot.edits[-1]["text"])
            self.clock.t += 61
            await home.state_link.beat(now=self.clock())
            await self.drain(home)
            self.assertEqual(home.bot.created, [], "opened before the 10 minutes")
            self.clock.t += 601
            await home.state_link.beat(now=self.clock())
            await self.drain(home)
            links = self._link_rows(home)
            self.assertEqual(len(links), 1, links)
            tid, link = links[0]
            card_text = home.bot.edits[-1]["text"]
            self.assertIn(topic_link(GROUP, tid), card_text)
            lowered = card_text.lower()
            self.assertTrue("did not answer" in lowered or "code opened" in lowered,
                            card_text)
            self.assertIn("code", str(link.get("reason") or "").lower(),
                          link.get("reason"))

        run(go())

    def test_restart_between_tap_and_choice_still_updates_the_card(self):
        home = self.make_channel("Hermes", adapter=TokenScripted("NO_REPLY"))
        self.start(home)
        restarted = None

        async def go():
            nonlocal restarted
            store = await self._ready(home)
            buttons = await self._post_card(home)
            await home.handle_topic_card_press(
                _button(buttons, f"Approve #{ISSUE}"), self.admin_id())
            await self.drain(home)
            self.assertTrue(approvals_mod.is_waiting(store, REPO, ISSUE))
            restarted = self.make_channel(
                "Hermes",
                adapter=TokenScripted(
                    f"ROUTE: #{ISSUE} new — Billing login | own design"))
            # The shared store survives a process restart even though the local channel
            # object and its adapter are new; its cards reload from the state dir.
            restarted.state_link.store = home.state_link.store
            restarted._rebuild_router()
            self.assertIn(
                self._approval_card(home).id,
                {c.id for c in restarted._topic_cards.values()},
                "the card did not survive the restart")
            self.clock.t += 61
            await restarted.state_link.beat(now=self.clock())
            await self.drain(restarted)
            links = self._link_rows(restarted)
            self.assertEqual(len(links), 1, links)
            tid, link = links[0]
            self.assertTrue(restarted.bot.edits,
                            "the restarted bot did not update the card")
            card_text = restarted.bot.edits[-1]["text"]
            self.assertIn(topic_link(GROUP, tid), card_text)
            self.assertIn("own design", card_text)
            self.assertEqual(link.get("reason"), "own design")

        run(go())

    def test_move_button_is_admin_only_uses_the_move_card_and_updates_the_card(self):
        adapter = TokenScripted(
            f"ROUTE: #{ISSUE} to {TOPIC} | back to the reported topic")
        home = self.make_channel("Hermes", adapter=adapter)
        self.start(home)

        async def go():
            await self._ready(home)
            await self._add_topic(home, 82, "Archive fixes")
            buttons = await self._post_card(home)
            await home.handle_topic_card_press(
                _button(buttons, f"Approve #{ISSUE}"), self.admin_id())
            await self.drain(home)
            self.clock.t += 61
            await home.state_link.beat(now=self.clock())
            await self.drain(home)
            move = _button(home.bot.edits[-1]["reply_markup"],
                           f"Move #{ISSUE}")
            self.assertIsNotNone(move, "the routed card has no Move button")
            # Non-admin cannot start a move.
            sent_before = len(home.bot.sent)
            refused = await home.handle_topic_card_press(move, 42)
            self.assertIn("admin", refused.lower())
            self.assertEqual(len(home.bot.sent), sent_before)
            # Admin press posts the existing move picker card.
            await home.handle_topic_card_press(move, self.admin_id())
            self.assertGreater(len(home.bot.sent), sent_before)
            picker_markup = home.bot.sent[-1]["reply_markup"]
            target = _button(picker_markup, "Archive fixes")
            self.assertIsNotNone(target, picker_markup)
            await home.handle_topic_card_press(target, self.admin_id())
            confirm = _button(home.bot.sent[-1]["reply_markup"]
                              if _button(home.bot.sent[-1]["reply_markup"],
                                         "Confirm move")
                              else home.bot.edits[-1]["reply_markup"],
                              "Confirm move")
            self.assertIsNotNone(confirm, "the move card has no Confirm move")
            await home.handle_topic_card_press(confirm, self.admin_id())
            await self.drain(home)
            links = self._link_rows(home)
            self.assertEqual([tid for tid, _link in links], [82], links)
            self.assertEqual(links[0][1].get("reason"),
                             "back to the reported topic")
            card_text = home._topic_card_text(self._approval_card(home))
            self.assertIn(topic_link(GROUP, 82), card_text)
            self.assertIn("Archive fixes", card_text)
            self.assertNotIn(topic_link(GROUP, TOPIC), card_text)
            edits = [e["text"] for e in home.bot.edits]
            self.assertTrue(any(topic_link(GROUP, 82) in text for text in edits),
                            "no card edit shows the new topic after the move")

        run(go())

    def admin_id(self):
        from tests.test_telegram_channel import ADMIN_ID
        return ADMIN_ID


if __name__ == "__main__":
    unittest.main()
