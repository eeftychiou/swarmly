"""Acceptance tests for #1124 S1: approval cards with undecided issues stay live."""

from __future__ import annotations

import unittest

from swarmly.state import approvals as approvals_mod
from swarmly.state import keys as K
from swarmly.telegram import admin_inbox as inbox_links
from swarmly.telegram import topic_cards as cards_mod
from swarmly.telegram.presence import Pulse
from tests.aio import run
from tests.test_home_card_handback_1080 import GROUP, HOME, REPO, HomeHandbackCase
from tests.test_telegram_channel import ADMIN_ID


class LiveApprovalCardTests(HomeHandbackCase):
    def test_four_issues_one_approved_then_handover_and_back_leaves_three(self):
        home, succ, other, members, topic_members = self._env()

        async def go():
            old_approve, _old_id = await self._seed(
                home, succ, other, members, topic_members,
                numbers=(1055, 1056, 1057, 1058))
            card_msg = next(m for m in reversed(home.bot.sent)
                            if m.get("reply_markup") is not None)
            await home.handle_topic_card_press(
                self._approve_for(card_msg, 1057), ADMIN_ID)
            await self.drain(home)
            self.assertTrue(approvals_mod.is_approved(
                home.state_link.store, REPO, 1057))

            await self._take_over(home, succ)
            await self._hand_back(home, succ, now=self.clock() + 2)

            open_cards = self._open_cards(home)
            self.assertEqual(len(open_cards), 1, open_cards)
            self.assertEqual(K.norm(open_cards[0]["owner"]), "hermes")
            live_items = [str(x) for x in open_cards[0]["items"]]
            self.assertEqual(len(live_items), 3, live_items)
            joined = "\n".join(live_items)
            for num in (1055, 1056, 1058):
                self.assertIn(f"#{num}", joined)
            self.assertNotIn("#1057", joined)

            # The live card works for the remaining three.
            returned = home.bot.sent[-1]
            await home.handle_topic_card_press(
                self._approve_for(returned, 1055), ADMIN_ID)
            await self.drain(home)
            self.assertTrue(approvals_mod.is_approved(
                home.state_link.store, REPO, 1055))
            # Pressing the old card does not approve #1056.
            await home.handle_topic_card_press(old_approve, ADMIN_ID)
            await self.drain(home)
            self.assertFalse(approvals_mod.is_approved(
                home.state_link.store, REPO, 1056))

        run(go())

    def test_press_on_old_card_names_and_links_live_card(self):
        home, succ, other, members, topic_members = self._env()

        async def go():
            old_approve, _old_id = await self._seed(
                home, succ, other, members, topic_members,
                numbers=(1055, 1056, 1057, 1058))
            succ_approve, _succ_id = await self._take_over(home, succ)
            await self._hand_back(home, succ, now=self.clock() + 2)

            open_cards = self._open_cards(home)
            self.assertEqual(len(open_cards), 1, open_cards)
            live = open_cards[0]
            expected_link = inbox_links.message_link(
                live["chat_id"], live["thread_id"], live["message_id"])
            self.assertTrue(expected_link)

            for ch, cb in ((home, old_approve), (succ, succ_approve)):
                answer = await ch.handle_topic_card_press(cb, ADMIN_ID)
                await self.drain(ch)
                self.assertIn(live["id"], answer)
                self.assertIn(expected_link, answer)
                self.assertFalse(approvals_mod.is_approved(
                    home.state_link.store, REPO, 1055))

        run(go())

    def test_press_on_dead_card_with_no_live_card_posts_one_and_links_it(self):
        home, succ, other, members, topic_members = self._env()

        async def go():
            old_approve, old_id = await self._seed(
                home, succ, other, members, topic_members,
                numbers=(1055, 1056, 1057))
            card_msg = next(m for m in reversed(home.bot.sent)
                            if m.get("reply_markup") is not None)
            await home.handle_topic_card_press(
                self._approve_for(card_msg, 1057), ADMIN_ID)
            await self.drain(home)

            # Simulate the pre-fix dead card: marked handled with undecided items.
            old_card = home._topic_cards[old_id]
            old_card.state = cards_mod.HANDLED
            home._save_topic_cards()
            rec = dict(home.state_link.store.read(K.home_card(old_id)))
            rec["state"] = "handled"
            await home.state_link.store.write(K.home_card(old_id), rec)
            self.assertEqual(self._open_cards(home), [])

            answer = await home.handle_topic_card_press(old_approve, ADMIN_ID)
            await self.drain(home)
            self.assertFalse(approvals_mod.is_approved(
                home.state_link.store, REPO, 1055))

            open_cards = self._open_cards(home)
            self.assertEqual(len(open_cards), 1, open_cards)
            live = open_cards[0]
            expected_link = inbox_links.message_link(
                live["chat_id"], live["thread_id"], live["message_id"])
            self.assertIn(live["id"], answer)
            self.assertIn(expected_link, answer)

        run(go())

    def test_after_upgrade_undecided_issues_on_dead_cards_get_one_new_card_once(self):
        home, succ, other, members, topic_members = self._env()

        async def go():
            _old_approve, old_id = await self._seed(
                home, succ, other, members, topic_members,
                numbers=(1055, 1056, 1057, 1058))
            card_msg = next(m for m in reversed(home.bot.sent)
                            if m.get("reply_markup") is not None)
            await home.handle_topic_card_press(
                self._approve_for(card_msg, 1057), ADMIN_ID)
            await self.drain(home)

            # Simulate two dead cards left behind before an upgrade.
            old_card = home._topic_cards[old_id]
            old_card.state = cards_mod.HANDLED
            home._save_topic_cards()
            rec = dict(home.state_link.store.read(K.home_card(old_id)))
            rec["state"] = "handled"
            await home.state_link.store.write(K.home_card(old_id), rec)

            dead2 = "dead-card-2"
            await home.state_link.store.write(K.home_card(dead2), {
                "id": dead2, "project": "app", "repo": REPO, "chat_id": GROUP,
                "thread_id": HOME, "state": "superseded", "superseded_by": "",
                "owner": "Hermes",
                "items": ["#1055 Fix 1055 (issue)", "#1059 Fix 1059 (issue)"],
                "item_states": {},
            })

            sent_before = len(home.bot.sent)
            await home.state_link.beat(now=self.clock() + 1)
            await self.drain(home)
            self.assertEqual(len(home.bot.sent), sent_before + 1, home.bot.sent)

            open_cards = self._open_cards(home)
            self.assertEqual(len(open_cards), 1, open_cards)
            joined = "\n".join(str(x) for x in open_cards[0]["items"])
            for num in (1055, 1056, 1058, 1059):
                self.assertIn(f"#{num}", joined)
            self.assertNotIn("#1057", joined)

            # A second beat does not post another card.
            await home.state_link.beat(now=self.clock() + 3)
            await self.drain(home)
            self.assertEqual(len(home.bot.sent), sent_before + 1, home.bot.sent)

        run(go())

    def test_failed_replacement_post_keeps_old_card_open(self):
        home, succ, other, members, topic_members = self._env()

        async def go():
            await self._seed(
                home, succ, other, members, topic_members, numbers=(1055,))
            succ._presence.note(Pulse(alias="Hermes", at=self.clock(), frozen=True))
            await home.state_link.store.write(K.topic_standin(HOME), {
                "coordinator": "Hermes", "stand_in": "Antigravity",
                "at": self.clock()})
            await succ.state_link.store.refresh()

            saved = succ.post_monitoring_card

            async def fail_post(**_kwargs):
                return None

            succ.post_monitoring_card = fail_post
            try:
                await succ.state_link.beat(now=self.clock())
                await self.drain(succ)
            finally:
                succ.post_monitoring_card = saved

            open_cards = self._open_cards(home)
            self.assertEqual(len(open_cards), 1, open_cards)
            self.assertEqual(K.norm(open_cards[0]["owner"]), "hermes")

        run(go())

    def test_github_closed_item_on_dead_card_is_not_recovered_repeatedly(self):
        home, succ, other, members, topic_members = self._env()
        home.config.limits.admin_inbox_topic_id = 50
        gh_states = {"#1055": "open", "#1056": "closed"}
        home.owed_item_reader = lambda _repo, ref: gh_states.get(str(ref), "open")

        async def go():
            _old_approve, old_id = await self._seed(
                home, succ, other, members, topic_members,
                numbers=(1055, 1056))
            old_card = home._topic_cards[old_id]
            old_card.state = cards_mod.HANDLED
            home._save_topic_cards()
            rec = dict(home.state_link.store.read(K.home_card(old_id)))
            rec["state"] = "handled"
            await home.state_link.store.write(K.home_card(old_id), rec)

            sent_before = len(home.bot.sent)
            await home.state_link.beat(now=self.clock() + 1)
            await self.drain(home)
            new_cards = [m for m in home.bot.sent[sent_before:]
                         if m.get("reply_markup") is not None]
            self.assertEqual(len(new_cards), 1, new_cards)
            open_cards = self._open_cards(home)
            self.assertEqual(len(open_cards), 1, open_cards)
            self.assertEqual(len(open_cards[0]["items"]), 1)
            self.assertIn("#1055", open_cards[0]["items"][0])

            # Close #1055 on GitHub without an admin decision, run inbox sweep and two beats.
            gh_states["#1055"] = "closed"
            await home._sync_admin_inbox(now=self.clock() + 2, check_github=True)
            after_sweep = len(home.bot.sent)
            for offset in (3, 4):
                await home.state_link.beat(now=self.clock() + offset)
                await self.drain(home)
            self.assertEqual(
                [m for m in home.bot.sent[after_sweep:]
                 if m.get("reply_markup") is not None],
                [],
                home.bot.sent[after_sweep:])

        run(go())

    def test_restart_on_same_state_dir_posts_no_duplicate_card(self):
        home, succ, other, members, topic_members = self._env()

        async def go():
            _old_approve, old_id = await self._seed(
                home, succ, other, members, topic_members,
                numbers=(1055, 1056))
            old_card = home._topic_cards[old_id]
            old_card.state = cards_mod.HANDLED
            home._save_topic_cards()
            rec = dict(home.state_link.store.read(K.home_card(old_id)))
            rec["state"] = "handled"
            await home.state_link.store.write(K.home_card(old_id), rec)

            await home.state_link.beat(now=self.clock() + 1)
            await self.drain(home)
            self.assertEqual(len(self._open_cards(home)), 1)

            restarted = self.make_channel(
                "Hermes", members=members, topic_members=topic_members,
                role="coordinator")
            restarted.state_link.start()
            await restarted.state_link.store.refresh()
            restarted._rebuild_router()
            await restarted.state_link.beat(now=self.clock() + 2)
            await self.drain(restarted)
            self.assertEqual(restarted.bot.sent, [], restarted.bot.sent)

        run(go())

    def test_dead_card_recovery_while_stand_in_is_in_charge(self):
        home, succ, other, members, topic_members = self._env()

        async def go():
            _old_approve, old_id = await self._seed(
                home, succ, other, members, topic_members,
                numbers=(1055, 1056))
            old_card = home._topic_cards[old_id]
            old_card.state = cards_mod.HANDLED
            home._save_topic_cards()
            rec = dict(home.state_link.store.read(K.home_card(old_id)))
            rec["state"] = "handled"
            await home.state_link.store.write(K.home_card(old_id), rec)

            succ._presence.note(Pulse(alias="Hermes", at=self.clock(), frozen=True))
            await home.state_link.store.write(K.topic_standin(HOME), {
                "coordinator": "Hermes", "stand_in": "Antigravity",
                "at": self.clock()})
            await succ.state_link.store.refresh()
            await succ.state_link.beat(now=self.clock() + 1)
            await self.drain(succ)
            self.assertEqual(len(succ.bot.sent), 1, succ.bot.sent)
            open_cards = self._open_cards(home)
            self.assertEqual(len(open_cards), 1, open_cards)
            self.assertEqual(K.norm(open_cards[0]["owner"]), "antigravity")

            await succ.state_link.beat(now=self.clock() + 2)
            await self.drain(succ)
            self.assertEqual(len(succ.bot.sent), 1, succ.bot.sent)

        run(go())

    def test_press_closed_item_on_old_card_does_not_post_duplicate_live_card(self):
        home, succ, other, members, topic_members = self._env()
        gh_states = {"#1055": "closed", "#1056": "open"}
        home.owed_item_reader = lambda _repo, ref: gh_states.get(str(ref), "open")

        async def go():
            old_approve, old_id = await self._seed(
                home, succ, other, members, topic_members,
                numbers=(1055, 1056))
            old_card = home._topic_cards[old_id]
            old_card.state = cards_mod.HANDLED
            home._save_topic_cards()
            rec = dict(home.state_link.store.read(K.home_card(old_id)))
            rec["state"] = "handled"
            await home.state_link.store.write(K.home_card(old_id), rec)

            await home.state_link.beat(now=self.clock() + 1)
            await self.drain(home)
            self.assertEqual(len(self._open_cards(home)), 1)
            sent_before = len(home.bot.sent)

            answer = await home.handle_topic_card_press(old_approve, ADMIN_ID)
            await self.drain(home)
            self.assertIn("already handled", answer.lower())
            self.assertEqual(len(self._open_cards(home)), 1)
            self.assertEqual(len(home.bot.sent), sent_before, home.bot.sent)

        run(go())

    def test_recover_once_marker_prevents_second_recovery_when_local_card_lost(self):
        home, succ, other, members, topic_members = self._env()

        async def go():
            _old_approve, old_id = await self._seed(
                home, succ, other, members, topic_members,
                numbers=(1055, 1056))
            old_card = home._topic_cards[old_id]
            old_card.state = cards_mod.HANDLED
            home._save_topic_cards()
            rec = dict(home.state_link.store.read(K.home_card(old_id)))
            rec["state"] = "handled"
            await home.state_link.store.write(K.home_card(old_id), rec)

            await home.state_link.beat(now=self.clock() + 1)
            await self.drain(home)
            open_cards = self._open_cards(home)
            self.assertEqual(len(open_cards), 1)
            recovered_id = open_cards[0]["id"]

            # Simulate losing the recovered card locally and closing its shared record;
            # the recover-once marker on old_id prevents a second recovery.
            home._topic_cards.pop(recovered_id, None)
            home._save_topic_cards()
            rec2 = dict(home.state_link.store.read(K.home_card(recovered_id)))
            rec2["state"] = "dismissed"
            await home.state_link.store.write(K.home_card(recovered_id), rec2)

            sent_before = len(home.bot.sent)
            await home.state_link.beat(now=self.clock() + 2)
            await self.drain(home)
            self.assertEqual(len(home.bot.sent), sent_before, home.bot.sent)

        run(go())


if __name__ == "__main__":
    unittest.main()
