"""Acceptance tests for #1124 S2: /approve #N approves an issue, PR still requires head."""

from __future__ import annotations

import unittest

from swarmly.state import approvals as approvals_mod
from swarmly.state import keys as K
from swarmly.telegram import topic_cards as cards_mod
from swarmly.telegram.channel import ChannelEvent
from tests.aio import run
from tests.test_home_card_handback_1080 import GROUP, HOME, REPO, HomeHandbackCase
from tests.test_telegram_channel import ADMIN_ID


class ApproveIssueCommandTests(HomeHandbackCase):
    def _event(self, text: str, *, author_id: int = ADMIN_ID) -> ChannelEvent:
        return ChannelEvent(
            chat_id=GROUP, thread_id=HOME, message_id=999,
            author_id=author_id, author_username="admin" if author_id == ADMIN_ID else "other",
            author_is_bot=False, text=text,
        )

    def test_slash_approve_issue_approves_it(self):
        home, succ, other, members, topic_members = self._env()

        async def go():
            await self._seed(home, succ, other, members, topic_members, numbers=(1055,))
            self.assertFalse(approvals_mod.is_approved(
                home.state_link.store, REPO, 1055))
            reply = await home._handle_approve(self._event("/approve #1055"))
            await self.drain(home)
            self.assertIn("Approved", reply)
            self.assertIn("1055", reply)
            self.assertTrue(approvals_mod.is_approved(
                home.state_link.store, REPO, 1055))

        run(go())

    def test_slash_approve_pr_without_head_is_refused(self):
        home, succ, other, members, topic_members = self._env()

        async def go():
            await self._seed(home, succ, other, members, topic_members, numbers=(1055,))
            project = home.effective_projects()["app"]
            await home.post_monitoring_card(
                project=project, kind=cards_mod.APPROVAL,
                items=["#42 Fix PR (pr)"],
                text="1 new PR in app needs approval.",
                repo=REPO, chat_id=GROUP, thread_id=HOME)

            for cmd in ("/approve #42", f"/approve {REPO}#42"):
                reply = await home._handle_approve(self._event(cmd))
                await self.drain(home)
                self.assertIn("head SHA", reply)
                self.assertFalse(approvals_mod.is_approved(
                    home.state_link.store, REPO, 42))

        run(go())

    def test_slash_approve_usage_mentions_issue_and_pr_head(self):
        home, succ, other, members, topic_members = self._env()

        async def go():
            await self._seed(home, succ, other, members, topic_members, numbers=(1055,))
            reply = await home._handle_approve(self._event("/approve"))
            self.assertIn("Usage: /approve #N (issue)", reply)
            self.assertIn("<head-sha> (PR)", reply)

        run(go())

    def test_non_admin_slash_approve_issue_is_refused(self):
        home, succ, other, members, topic_members = self._env()

        async def go():
            await self._seed(home, succ, other, members, topic_members, numbers=(1055,))
            home.config.is_member = lambda *_a, **_kw: True
            reply = await home._handle_approve(
                self._event("/approve #1055", author_id=ADMIN_ID + 1))
            self.assertIn("only the admin", reply)
            self.assertFalse(approvals_mod.is_approved(
                home.state_link.store, REPO, 1055))

        run(go())

    def test_slash_approve_pr_known_only_from_topic_link_is_refused(self):
        home, succ, other, members, topic_members = self._env()

        async def go():
            await self._seed(home, succ, other, members, topic_members, numbers=(1055,))
            topic_rec = dict(home.state_link.store.read(K.topic(81)) or {})
            topic_rec["links"] = [{
                "role": "work",
                "ref": f"https://github.com/{REPO}/pull/42",
                "kind": "pr",
            }]
            await home.state_link.store.write(K.topic(81), topic_rec)

            reply = await home._handle_approve(self._event("/approve #42"))
            await self.drain(home)
            self.assertIn("head SHA", reply)
            self.assertFalse(approvals_mod.is_approved(
                home.state_link.store, REPO, 42))

        run(go())

    def test_slash_approve_issue_updates_open_approval_card_and_inbox(self):
        home, succ, other, members, topic_members = self._env()
        for ch in (home, succ, other):
            ch.config.limits.admin_inbox_topic_id = 50

        async def go():
            _approve, card_id = await self._seed(
                home, succ, other, members, topic_members, numbers=(1055, 1056))
            card = home._topic_cards[card_id]
            self.assertEqual(card.item_states, {})

            reply = await home._handle_approve(self._event("/approve #1055"))
            await self.drain(home)
            self.assertIn("Approved", reply)
            self.assertEqual(card.item_states.get("0"), "approved")

        run(go())

    def test_typed_unapproval_still_syncs_open_approval_card(self):
        home, succ, other, members, topic_members = self._env()
        for ch in (home, succ, other):
            ch.config.limits.admin_inbox_topic_id = 50

        async def go():
            _approve, card_id = await self._seed(
                home, succ, other, members, topic_members, numbers=(1055, 1056))
            card = home._topic_cards[card_id]
            await home.handle_event(self._event("unapprove #1055"))
            await self.drain(home)
            self.assertEqual(card.item_states.get("0"), "dismissed")

        run(go())

    def test_slash_approve_github_item_meta_is_pr_and_issue(self):
        home, succ, other, members, topic_members = self._env()

        async def go():
            await self._seed(home, succ, other, members, topic_members, numbers=(1055,))

            async def fake_meta(_repo, number):
                return {"is_pr": int(number) == 42}

            home.state_link._github_item_meta = fake_meta
            pr_reply = await home._handle_approve(self._event("/approve #42"))
            self.assertIn("head SHA", pr_reply)
            self.assertFalse(approvals_mod.is_approved(
                home.state_link.store, REPO, 42))

            issue_reply = await home._handle_approve(self._event("/approve #43"))
            self.assertIn("Approved", issue_reply)
            self.assertTrue(approvals_mod.is_approved(
                home.state_link.store, REPO, 43))

        run(go())


if __name__ == "__main__":
    unittest.main()
