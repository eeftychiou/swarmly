"""Acceptance tests for #1080: approval cards after a stand-in hands back.

A coordinator stand-in posts its own cards. When the assigned coordinator returns, every
undecided item must have one working card owned by the returning coordinator, the stand-in's
card must stop working, and a bot that was never the recorded stand-in must still be refused.
"""

from __future__ import annotations

import unittest

from swarmly.state import approvals as approvals_mod
from swarmly.state import keys as K
from swarmly.telegram import topic_cards as cards_mod
from swarmly.telegram.presence import Pulse
from tests.aio import run
from tests.test_home_coordinator_983 import HomeCase
from tests.test_telegram_channel import ADMIN_ID, GROUP
from tests.test_topic_cards import flatten

HOME = 80
TOPIC = 81
REPO = "org/app"


class HomeHandbackCase(HomeCase):
    def _env(self):
        members = {"Hermes": {"roles": ["coordinator"]},
                   "Antigravity": {"roles": ["reviewer"]},
                   "Reasonix": {"roles": ["developer"]},
                   "Codex": {"roles": ["developer"]}}
        topic_members = {
            (None, HOME): {"Hermes": {"roles": ["coordinator"]},
                           "Antigravity": {"roles": ["reviewer"]},
                           "Reasonix": {"roles": ["developer"]}},
            (None, TOPIC): {"Hermes": {"roles": ["coordinator"]},
                            "Antigravity": {"roles": ["reviewer"]},
                            "Reasonix": {"roles": ["developer"]}},
        }
        home = self.make_channel("Hermes", members=members,
                                 topic_members=topic_members, role="coordinator")
        succ = self.make_channel("Antigravity", members=members,
                                 topic_members=topic_members, role="reviewer")
        other = self.make_channel("Reasonix", members=members,
                                  topic_members=topic_members, role="developer")
        self.start(home, succ, other)
        return home, succ, other, members, topic_members

    async def _seed(self, home, succ, other, members, topic_members, numbers=(12, 13)):
        from swarmly.state import keys as K
        await home.state_link.store.claim_lease(10 ** 6)
        await self.seed_project(home.state_link.store, members=members,
                                topic_members=topic_members)
        for ch in (home, succ, other):
            await ch.state_link.store.refresh()
            ch._rebuild_router()
        await self.seed_topics(home.state_link.store, linked=False, approved=True)
        for number in numbers:
            await home.state_link.store.write(K.approval(REPO, number), None)
        for ch in (home, succ, other):
            await ch.state_link.store.refresh()
            ch._rebuild_router()
        for ch in (home, succ, other):
            ch._presence.note(Pulse(alias="Hermes", at=self.clock()))
            ch._presence.note(Pulse(alias="Antigravity", at=self.clock()))
            ch._presence.note(Pulse(alias="Reasonix", at=self.clock()))
        project = home.effective_projects()["app"]
        await home.post_monitoring_card(
            project=project, kind=cards_mod.APPROVAL,
            items=[f"#{number} Fix {number} (issue)" for number in numbers],
            text=f"{len(numbers)} new GitHub items in app need approval.",
            repo=REPO, chat_id=GROUP, thread_id=HOME)
        card_msg = next(m for m in reversed(home.bot.sent)
                        if m.get("reply_markup") is not None)
        old_buttons = flatten(card_msg["reply_markup"])
        old_approve = next(data for label, data in old_buttons
                           if str(label).startswith(cards_mod.APPROVE_LABEL + " "))
        return old_approve, old_approve.split(":")[2]

    async def _take_over(self, home, succ, standin="Antigravity"):
        succ._presence.note(Pulse(alias="Hermes", at=self.clock(), frozen=True))
        await home.state_link.store.write(K.topic_standin(HOME), {
            "coordinator": "Hermes", "stand_in": standin, "at": self.clock()})
        await succ.state_link.store.refresh()
        await succ.state_link.beat(now=self.clock())
        await self.drain(succ)
        cards_sent = [m for m in succ.bot.sent if m.get("reply_markup") is not None]
        self.assertTrue(cards_sent, succ.bot.sent)
        card_msg = cards_sent[-1]
        new_buttons = flatten(card_msg["reply_markup"])
        new_approve = next(data for label, data in new_buttons
                           if str(label).startswith(cards_mod.APPROVE_LABEL + " "))
        return new_approve, new_approve.split(":")[2]

    async def _hand_back(self, home, succ, now):
        for ch in (home, succ):
            ch._presence.note(Pulse(alias="Hermes", at=self.clock(), frozen=True))
            ch._presence.note(Pulse(alias="Hermes", at=self.clock()))
        home._frozen = False
        succ._frozen = False
        await home.state_link.beat(now=now)
        await self.drain(home)
        await succ.state_link.store.refresh()

    def _open_cards(self, home):
        out = []
        store = home.state_link.store
        for key in store.keys(K.HOME_CARD_PREFIX):
            rec = store.read(key)
            if isinstance(rec, dict) and str(rec.get("state") or "open") == "open":
                out.append(dict(rec, _write_pos=store.log.get(key).pos
                                if store.log.get(key) is not None else None,
                                _writer=store.log.get(key).writer
                                if store.log.get(key) is not None else ""))
        return out

    def _approve(self, card_msg):
        return next(data for label, data in flatten(card_msg["reply_markup"])
                    if str(label).startswith(cards_mod.APPROVE_LABEL + " "))

    def _approve_for(self, card_msg, number):
        return next(data for label, data in flatten(card_msg["reply_markup"])
                    if str(label).startswith(cards_mod.APPROVE_LABEL + " ")
                    and f"#{number}" in str(label))


class HandbackTests(HomeHandbackCase):
    def test_takeover_then_handback_leaves_one_working_card_owned_by_coordinator(self):
        home, succ, other, members, topic_members = self._env()

        async def go():
            old_approve, old_id = await self._seed(
                home, succ, other, members, topic_members)
            succ_approve, succ_id = await self._take_over(home, succ)
            self.assertNotEqual(succ_id, old_id)
            # Hand back: the assigned coordinator is up again; its beat clears the stand-in
            # and takes the cards back.
            await self._hand_back(home, succ, now=self.clock() + 2)
            self.assertEqual(len(home.bot.sent), 2, home.bot.sent)
            returned = home.bot.sent[-1]
            self.assertIn("#12", returned["text"])
            self.assertIn("#13", returned["text"])
            open_cards = self._open_cards(home)
            self.assertEqual(len(open_cards), 1, open_cards)
            self.assertEqual(K.norm(open_cards[0]["owner"]), "hermes")
            self.assertEqual(K.norm(open_cards[0]["_writer"]), "hermes")
            returned_approve = self._approve_for(returned, 12)
            self.assertEqual(returned_approve.split(":")[2], open_cards[0]["id"])
            # The stand-in's old card no longer works.
            answer = await succ.handle_topic_card_press(succ_approve, ADMIN_ID)
            await self.drain(succ)
            self.assertFalse(approvals_mod.is_approved(
                home.state_link.store, REPO, 12),
                f"the stand-in's old card still approved #12: {answer}")
            # The old coordinator's original card no longer works either.
            answer = await home.handle_topic_card_press(old_approve, ADMIN_ID)
            await self.drain(home)
            self.assertFalse(approvals_mod.is_approved(
                home.state_link.store, REPO, 12),
                f"the original card still approved #12: {answer}")
            # The returning coordinator's card works.
            await home.handle_topic_card_press(returned_approve, ADMIN_ID)
            await self.drain(home)
            self.assertTrue(approvals_mod.is_approved(
                home.state_link.store, REPO, 12),
                "the returning coordinator's card did not work")
            # A second beat does not post another card.
            await home.state_link.beat(now=self.clock() + 5)
            await self.drain(home)
            self.assertEqual(len(home.bot.sent), 2, home.bot.sent)

        run(go())

    def test_item_approved_while_stand_in_was_in_charge_gets_no_new_card(self):
        home, succ, other, members, topic_members = self._env()

        async def go():
            await self._seed(home, succ, other, members, topic_members, numbers=(12,))
            succ_approve, _succ_id = await self._take_over(home, succ)
            await succ.handle_topic_card_press(succ_approve, ADMIN_ID)
            await self.drain(succ)
            self.assertTrue(approvals_mod.is_approved(
                home.state_link.store, REPO, 12))
            sent_before = len(home.bot.sent)
            await self._hand_back(home, succ, now=self.clock() + 2)
            self.assertEqual(len(home.bot.sent), sent_before,
                             "an approved item got a new card after handback")
            self.assertTrue(approvals_mod.is_approved(
                home.state_link.store, REPO, 12))
            self.assertEqual(self._open_cards(home), [])

        run(go())

    def test_bot_never_the_recorded_stand_in_is_still_refused_and_logged_once(self):
        home, succ, other, members, topic_members = self._env()

        async def go():
            _old, old_id = await self._seed(
                home, succ, other, members, topic_members, numbers=(12,))
            # Reasonix is a project member but was never the recorded stand-in. It writes a
            # complete successor card + proof + marker against Hermes's live card.
            fake = "reasonix-fake-successor"
            rstore = other.state_link.store
            await rstore.write(K.home_card(fake), {
                "id": fake, "project": "app", "repo": REPO, "chat_id": GROUP,
                "thread_id": HOME, "state": "open", "owner": "Reasonix",
                "items": ["#99 Attacker chosen item"], "item_states": {},
                "supersedes": old_id,
            })
            await rstore.write(K.home_card_issued("Reasonix", fake), {
                "id": fake, "owner": "Reasonix", "by": "Reasonix", "project": "app",
                "repo": REPO, "chat_id": GROUP, "thread_id": HOME,
                "items": ["#99 Attacker chosen item"], "supersedes": old_id,
                "at": self.clock(),
            })
            await rstore.write(K.home_card_superseded("Reasonix", old_id), {
                "card_id": old_id, "by": "Reasonix", "at": self.clock(),
                "superseded_by": fake,
            })
            await home.state_link.store.refresh()
            with self.assertLogs("swarmly.telegram", level="WARNING") as logs:
                for offset in (0, 1, 2):
                    await home.state_link.beat(now=self.clock() + offset)
                    await self.drain(home)
            ignored = [line for line in logs.output
                       if "ignored unverified card record" in line and fake in line]
            self.assertEqual(len(ignored), 1, logs.output)
            self.assertEqual(len(home.bot.sent), 1, home.bot.sent)
            self.assertFalse(approvals_mod.is_approved(
                home.state_link.store, "org/app", 99))
            # The legitimate card still works.
            old_approve = self._approve(home.bot.sent[0])
            await home.handle_topic_card_press(old_approve, ADMIN_ID)
            await self.drain(home)
            self.assertTrue(approvals_mod.is_approved(
                home.state_link.store, REPO, 12))

        run(go())

    def test_two_takeovers_in_a_row_leave_no_duplicate_cards(self):
        home, succ, other, members, topic_members = self._env()

        async def go():
            await self._seed(home, succ, other, members, topic_members, numbers=(12,))
            await self._take_over(home, succ, standin="Antigravity")
            # The first stand-in is gone and the second stand-in takes over directly.
            for ch in (succ, other):
                ch._presence.note(Pulse(alias="Hermes", at=self.clock(), frozen=True))
                ch._presence.note(Pulse(alias="Antigravity", at=self.clock(),
                                        frozen=True))
            await home.state_link.store.write(K.topic_standin(HOME), {
                "coordinator": "Hermes", "stand_in": "Reasonix", "at": self.clock() + 1})
            await other.state_link.store.refresh()
            await other.state_link.beat(now=self.clock() + 1)
            await self.drain(other)
            self.assertEqual(len(other.bot.sent), 1, other.bot.sent)
            open_cards = self._open_cards(home)
            self.assertEqual(len(open_cards), 1, open_cards)
            self.assertEqual(K.norm(open_cards[0]["owner"]), "reasonix")
            # Hand back after both takeovers.
            await self._hand_back(home, succ, now=self.clock() + 2)
            open_cards = self._open_cards(home)
            self.assertEqual(len(open_cards), 1, open_cards)
            self.assertEqual(K.norm(open_cards[0]["owner"]), "hermes")
            self.assertEqual(len(home.bot.sent), 2, home.bot.sent)

        run(go())

    def test_original_card_refused_after_handback_before_recovery_runs(self):
        home, succ, other, members, topic_members = self._env()

        async def go():
            old_approve, _old_id = await self._seed(
                home, succ, other, members, topic_members, numbers=(12,))
            await self._take_over(home, succ)
            # The stand-in record is gone (role returned) but the coordinator has not run
            # its card sync yet; the original card's shared record was overwritten by the
            # stand-in, so it is no longer a valid current-coordinator record.
            await home.state_link.store.write(K.topic_standin(HOME), None)
            for ch in (home, succ):
                ch._presence.note(Pulse(alias="Hermes", at=self.clock()))
                await ch.state_link.store.refresh()
                ch._rebuild_router()
            answer = await home.handle_topic_card_press(old_approve, ADMIN_ID)
            await self.drain(home)
            self.assertFalse(approvals_mod.is_approved(
                home.state_link.store, REPO, 12),
                f"the original card worked before recovery: {answer}")

        run(go())

    def test_returning_coordinator_reuses_its_open_card_instead_of_duplicating(self):
        home, succ, other, members, topic_members = self._env()

        async def go():
            await self._seed(home, succ, other, members, topic_members, numbers=(12,))
            succ_approve, succ_id = await self._take_over(home, succ)
            # Simulate a duplicate open record left by an earlier buggy takeover, owned by
            # the same recorded stand-in while it was active.
            dup = "duplicate-standin-card"
            await succ.state_link.store.write(K.home_card(dup), {
                "id": dup, "project": "app", "repo": REPO, "chat_id": GROUP,
                "thread_id": HOME, "state": "open", "owner": "Antigravity",
                "items": ["#12 Fix 12 (issue)"], "item_states": {},
            })
            await home.state_link.store.refresh()
            await self._hand_back(home, succ, now=self.clock() + 2)
            open_cards = self._open_cards(home)
            self.assertEqual(len(open_cards), 1, open_cards)
            self.assertEqual(K.norm(open_cards[0]["owner"]), "hermes")
            # Initial card + one replacement, never a duplicate.
            self.assertEqual(len(home.bot.sent), 2, home.bot.sent)
            self.assertNotIn(succ_id, {rec["id"] for rec in open_cards})
            self.assertNotIn(dup, {rec["id"] for rec in open_cards})

        run(go())

    def test_stand_in_history_survives_a_compacted_log(self):
        home, succ, other, members, topic_members = self._env()

        async def go():
            await self._seed(home, succ, other, members, topic_members, numbers=(12,))
            await self._take_over(home, succ)
            # The hand-back happens while the card sync is unavailable, then the log is
            # compacted into a snapshot: only the holder-written history remains.
            for ch in (home, succ):
                ch._presence.note(Pulse(alias="Hermes", at=self.clock()))
                ch._presence.note(Pulse(alias="Antigravity", at=self.clock()))
            await home.state_link.store.refresh()
            saved = home._sync_home_cards

            async def noop(*, now=None):
                return 0

            home._sync_home_cards = noop
            try:
                self.assertEqual(await home._sync_topic_standins(
                    now=self.clock() + 2), 1)
            finally:
                home._sync_home_cards = saved
            self.assertIsNone(home.state_link.store.read(K.topic_standin(HOME)))
            home.state_link.store.log.compact()
            await home._sync_home_cards(now=self.clock() + 3)
            await self.drain(home)
            open_cards = self._open_cards(home)
            self.assertEqual(len(open_cards), 1, open_cards)
            self.assertEqual(K.norm(open_cards[0]["owner"]), "hermes")

        run(go())

    def test_admin_inbox_links_point_to_the_returning_coordinator_card(self):
        home, succ, other, members, topic_members = self._env()
        for channel in (home, succ, other):
            channel.config.limits.admin_inbox_topic_id = 50

        async def go():
            await self._seed(home, succ, other, members, topic_members, numbers=(12,))
            self.assertTrue(any(key.startswith("card:") for key in home._inbox_links))
            _succ_approve, succ_id = await self._take_over(home, succ)
            self.assertIn(f"card:{succ_id}", succ._inbox_links)
            await self._hand_back(home, succ, now=self.clock() + 2)
            await succ.state_link.beat(now=self.clock() + 2)
            await self.drain(succ)
            open_cards = self._open_cards(home)
            self.assertEqual(len(open_cards), 1, open_cards)
            working = open_cards[0]["id"]
            home_links = [key for key in home._inbox_links if key.startswith("card:")]
            self.assertEqual(home_links, [f"card:{working}"], home._inbox_links)
            self.assertNotIn(f"card:{succ_id}", succ._inbox_links)

        run(go())

    def test_after_upgrade_stranded_stand_in_card_is_recovered(self):
        home, succ, other, members, topic_members = self._env()

        async def go():
            _old_approve, old_id = await self._seed(
                home, succ, other, members, topic_members, numbers=(12,))
            _succ_approve, succ_id = await self._take_over(home, succ)
            # Simulate the pre-fix hand-back: the stand-in record is cleared, leaving the
            # stand-in's card open and owned by a bot that is no longer the coordinator.
            await home.state_link.store.write(K.topic_standin(HOME), None)
            for ch in (home, succ):
                ch._presence.note(Pulse(alias="Hermes", at=self.clock()))
                await ch.state_link.store.refresh()
                ch._rebuild_router()
            await home.state_link.beat(now=self.clock() + 2)
            await self.drain(home)
            open_cards = self._open_cards(home)
            self.assertTrue(open_cards, "stranded card was not replaced")
            self.assertEqual(len(open_cards), 1, open_cards)
            self.assertEqual(K.norm(open_cards[0]["owner"]), "hermes")
            self.assertNotEqual(open_cards[0]["id"], succ_id)
            self.assertEqual(len(home.bot.sent), 2, home.bot.sent)
            returned = home.bot.sent[-1]
            await home.handle_topic_card_press(self._approve_for(returned, 12), ADMIN_ID)
            await self.drain(home)
            self.assertTrue(approvals_mod.is_approved(
                home.state_link.store, REPO, 12),
                "the recovered card did not work")

        run(go())


if __name__ == "__main__":
    unittest.main()
