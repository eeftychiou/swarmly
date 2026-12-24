"""Owning an item settles its rows, and closing by hand is scoped (issue #603).

Live: progress rows for #593 stayed open after the research landed and both slices merged, and
``PHASE: #593 done`` closed nothing; then a bare ``/owed close`` wiped live item and CI rows in
the discussion. Two facts fix that: an authorized ``PHASE: #N done`` settles that item's
``progress`` and ``hand-off`` rows, and the admin's close is scoped -- bare closes only the
discussion's own rows, ``#N`` one item's, ``--all`` the whole discussion.
"""

import asyncio
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

from swarmly.state import keys as K
from swarmly.telegram import owed as ow
from swarmly.telegram.channel import AgentChannel
from tests.test_owed_topic_done import TOPIC, channel_with, handoff, open_ids
from tests.test_telegram_channel import ADMIN_ID, event

NOW = 2_000_000_000.0


def iso(epoch):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch))


def progress(item="#601", debtor="Reasonix", topic=TOPIC):
    """A live item row: ``progress`` is what the round's sweep opens, not a discussion row."""
    return ow.Row(kind="progress", item=item, debtor=debtor, owes=f"progress on {item}",
                  topic=topic, created_at=NOW - 7200, updated_at=NOW - 7200)


def link(number=601, ident="L1", role="work"):
    return {"id": ident, "provider": "github", "kind": "pr", "role": role,
            "ref": f"https://github.com/owner/swarmly/pull/{number}",
            "status": "open", "phase": "development", "updated_at": iso(NOW - 3600)}


class TestClosingByHand(unittest.TestCase):
    """``/owed close`` from the admin: the three forms, each scoped and each answering."""

    def admin(self, text, thread_id=307):
        return event(text, author_id=ADMIN_ID, username="admin", is_bot=False,
                     thread_id=thread_id)

    def test_bare_close_keeps_a_live_item_row(self):
        live = progress("#601", topic=TOPIC)
        channel, store = channel_with([handoff(), live], {})
        reply = channel._handle_command(self.admin("/owed@HermesBot close"))
        self.assertIn("Closed 1", reply)                     # the hand-off, not the item row
        self.assertIn("Codex", reply)
        self.assertIn("item row", reply)                     # and the reply says what it kept
        self.assertEqual(open_ids(store), [live.id])

    def test_close_a_ref_closes_that_items_rows(self):
        mine = progress("#601")
        other = progress("#602", debtor="Codex")
        channel, store = channel_with([mine, other], {})
        reply = channel._handle_command(self.admin("/owed@HermesBot close #601"))
        self.assertIn("#601", reply)
        self.assertIn("Closed 1", reply)
        self.assertEqual(open_ids(store), [other.id])

    def test_a_ref_can_name_one_debtor(self):
        mine = progress("#601")
        theirs = progress("#601", debtor="Codex")
        channel, store = channel_with([mine, theirs], {})
        reply = channel._handle_command(self.admin("/owed@HermesBot close #601 @Reasonix"))
        self.assertIn("Closed 1", reply)
        self.assertEqual(open_ids(store), [theirs.id])

    def test_all_closes_the_discussion_including_its_linked_items(self):
        placed = handoff()
        linked = progress("#601", topic="")       # an item row, no place of its own
        unlinked = progress("#602", debtor="Codex", topic="")
        channel, store = channel_with(
            [placed, linked, unlinked], {K.topic(307): {"links": [link(601)]}})
        reply = channel._handle_command(self.admin("/owed@HermesBot close --all"))
        self.assertIn("Closed 2", reply)
        self.assertEqual(open_ids(store), [unlinked.id])

    def test_all_and_a_ref_together_are_refused(self):
        placed = handoff()
        channel, store = channel_with([placed], {})
        reply = channel._handle_command(self.admin("/owed@HermesBot close --all #601"))
        self.assertIn("Usage", reply)
        self.assertEqual(open_ids(store), [placed.id])

    def test_all_with_no_registry_still_closes_the_rows_placed_there(self):
        placed = handoff()
        linked = progress("#601", topic="")
        channel, store = channel_with([placed, linked], {})
        reply = channel._handle_command(self.admin("/owed@HermesBot close --all"))
        self.assertIn("Closed 1", reply)
        self.assertEqual(open_ids(store), [linked.id])


class PhaseDoneSettles(unittest.TestCase):
    """The coordinator's line (and the admin's command) on a link whose phase becomes done."""

    def link(self, tmp):
        from tests.test_state_link import FakeGroup, link_for
        from tests.test_state_store import Clock as StoreClock
        clock = StoreClock()
        link = link_for(FakeGroup(clock), "Claudebot", clock, coordinator=True)
        link.channel.config.projects = {"p": SimpleNamespace(repo="o/r")}
        link.channel.config.is_admin = lambda author: author == 1
        link.channel.config.identity.name = "Claude_obot"
        store = ow.OwedStore("Claudebot", state_dir=Path(tmp), clock=lambda: NOW)
        link.channel.owed_store = lambda: store
        # Lazy on purpose: on the parent commit the method does not exist, and this test must
        # reach its assertion (the row stays open) rather than error while setting up.
        link.channel.owed_settle_item_done = (
            lambda item, now=None: AgentChannel.owed_settle_item_done(link.channel, item))

        async def start():
            await link.store.start()
            await link.store.claim_lease(10 ** 6)
            for number in (601, 602):
                await link.approve_item("o/r", number, by="admin:1")

        asyncio.run(start())
        return link, store

    @staticmethod
    async def say(link, text, thread=55):
        link.note_reply(-100, thread, text)
        await asyncio.gather(*list(link._tasks))

    def test_phase_done_settles_the_items_progress_and_hand_off_rows(self):
        with tempfile.TemporaryDirectory() as tmp:
            link, store = self.link(tmp)
            item_progress = progress("#601", topic="")
            item_handoff = ow.Row(kind="handoff", item="#601", debtor="Codex",
                                  owes="an answer", waiting_on="Claudebot",
                                  created_at=NOW - 3600, updated_at=NOW - 3600)
            unrelated = progress("#602", debtor="Codex", topic="")
            store.save_all([item_progress, item_handoff, unrelated])
            asyncio.run(self.say(link, "LINK: #601\nPHASE: #601 done"))
            self.assertEqual([row.id for row in store.open_rows()], [unrelated.id])

    def test_the_admin_phase_command_settles_too(self):
        with tempfile.TemporaryDirectory() as tmp:
            link, store = self.link(tmp)
            store.save_all([progress("#601", topic="")])
            asyncio.run(self.say(link, "LINK: #601"))
            reply = asyncio.run(link.registry_command(SimpleNamespace(
                text="/phase #601 done", author_id=1, author_is_bot=False,
                chat_id=-100, thread_id=55)))
            self.assertIn("Recorded", reply)
            self.assertEqual(store.open_rows(), [])

    def test_a_repeated_done_line_does_not_settle_a_row_opened_after_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            link, store = self.link(tmp)
            asyncio.run(self.say(link, "LINK: #601\nPHASE: #601 done"))
            later = ow.Row(kind="handoff", item="#601", debtor="Codex", owes="an answer",
                           waiting_on="Claudebot", created_at=NOW + 60,
                           updated_at=NOW + 60)
            store.save_all([later])
            asyncio.run(self.say(link, "PHASE: #601 done"))       # already done: no new fact
            self.assertEqual([row.id for row in store.open_rows()], [later.id])

    def test_a_done_phase_for_another_item_settles_nothing_here(self):
        with tempfile.TemporaryDirectory() as tmp:
            link, store = self.link(tmp)
            ours = progress("#601", topic="")
            store.save_all([ours])
            asyncio.run(self.say(link, "LINK: #602\nPHASE: #602 done"))
            self.assertEqual([row.id for row in store.open_rows()], [ours.id])


if __name__ == "__main__":
    unittest.main()
