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
            reply = await home._handle_approve(
                self._event("/approve #1055", author_id=ADMIN_ID + 1))
            self.assertEqual(reply, "")
            self.assertFalse(approvals_mod.is_approved(
                home.state_link.store, REPO, 1055))

        run(go())


if __name__ == "__main__":
    unittest.main()
