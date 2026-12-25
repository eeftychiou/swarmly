"""Non-member membership in owed rows, WAIT lines and the GitHub poll (§6.4 tail, #653).

The routing half (#640) keeps a non-member out of a project's topics. Three paths create a
turn without going through routing -- an owed row's wake, a WAIT line's row, and a GitHub
poll notification -- and this file pins that they are dropped for a non-member too: no
adapter call, the bot's own row closes as "not a member", and the admin gets the same
one-line notice at most once per topic per hour. A member works; an empty member list means
nobody (#824/P3), so a project with no members wakes nothing.
"""

from __future__ import annotations

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from swarmly.telegram import owed as ow
from tests.aio import run
from tests.test_telegram_channel import GROUP, event, make_channel, make_config
from tests.test_transport_enforcement import Recording

TOPIC = 9400
BOT = "Hermes"
PEERS = {"Codex": "CodexBot", "Claudebot": "Claude_obot"}
FOREIGN = {"Claudebot": {"roles": ["coordinator"]},
           "Codex": {"roles": ["developer"]}}
MINE = dict(FOREIGN, Hermes={"roles": ["developer"]})


def _config(members):
    project = {"repo": "org/app", "topics": [TOPIC]}
    if members is not None:
        project["members"] = members
    return make_config(peers=PEERS, projects={"app": project})


def channel_with_table(*, members=FOREIGN, adapter=None):
    """The owed-wake harness, with the topic bound to project ``app``."""
    bus = TemporaryDirectory()
    channel = make_channel(_config(members), adapter=adapter or Recording("on it"))
    channel._test_bus = bus
    channel.bot = object()
    directory = TemporaryDirectory()
    store = ow.OwedStore(BOT, state_dir=Path(directory.name), clock=lambda: 1000.0)
    channel.owed_store = lambda: store
    channel._test_table = (directory, store)
    turns = []
    channel._run_own_task = lambda text, chat, thread, name: turns.append(
        (text, chat, thread, name))
    channel._test_turns = turns
    notices = []
    channel._post_notice = lambda text, chat, thread: notices.append((text, chat, thread))
    channel._test_notices = notices
    channel.topics.remember(GROUP, TOPIC, "app")
    channel._topic_adapter = lambda workdir, suffix: adapter or channel.adapter
    return channel


def row(topic, **fields):
    """One head-bound row this bot owes, in *topic*."""
    fields.setdefault("kind", "verdict")
    fields.setdefault("item", "#146")
    fields.setdefault("debtor", BOT)
    fields.setdefault("owes", "a verdict on c166987")
    fields.setdefault("head", "c166987")
    fields.setdefault("observed", "green")
    fields.setdefault("woken", "pending")
    return ow.Row(topic=topic, **fields)


class OwedRowMembershipTests(unittest.TestCase):
    def channel(self, **kw):
        channel = channel_with_table(**kw)
        self.addCleanup(channel._test_table[0].cleanup)
        return channel

    def test_an_owed_row_in_a_foreign_project_wakes_no_turn(self):
        channel = self.channel()
        token = channel.topics.context(GROUP, TOPIC)
        channel._test_table[1].save_all([row(token), row(token, item="#147")])

        channel.owed_wake_tick(now=1000.0)

        self.assertEqual(channel._test_turns, [])
        saved = channel._test_table[1].load()
        self.assertTrue(all(not r.is_open for r in saved), saved)
        self.assertEqual({r.closed_by for r in saved}, {"not a member"})
        # One line for the topic, not one per row.
        self.assertEqual(len(channel._test_notices), 1)
        self.assertIn("not assigned to project app", channel._test_notices[0][0])

        # And it is rate-limited: another row an hour is not a second line...
        channel._test_table[1].save_all([row(token, item="#148")])
        channel.owed_wake_tick(now=1100.0)
        self.assertEqual(len(channel._test_notices), 1)
        # ...but past the hour it is.
        channel._test_table[1].save_all([row(token, item="#149")])
        channel.owed_wake_tick(now=5000.0)
        self.assertEqual(len(channel._test_notices), 2)

    def test_a_waiter_line_for_a_non_member_is_dropped_like_an_owed_row(self):
        """The WAIT input itself: a peer's WAIT line opens the row, the tick drops it."""
        channel = self.channel()
        here = event("@CodexBot note", thread_id=TOPIC, message_id=5)
        channel.apply_wait_lines("WAIT progress #1 from Hermes", here)
        rows = channel._test_table[1].load()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].debtor.lower(), BOT.lower())

        channel.owed_wake_tick(now=1000.0)
        self.assertEqual(channel._test_turns, [])
        saved = channel._test_table[1].load()[0]
        self.assertEqual((saved.state, saved.closed_by), (ow.CLOSED, "not a member"))
        self.assertEqual(len(channel._test_notices), 1)

    def test_the_wake_loop_never_starts_a_non_member_turn_by_itself(self):
        """Last line of defence: even if the sweep that closes the row did not run (or could
        not place its topic), the wake loop must not dispatch a non-member's turn."""
        channel = self.channel()
        channel._settle_stale_in_store = lambda *a, **kw: []      # the sweep closes nothing
        token = channel.topics.context(GROUP, TOPIC)
        channel._test_table[1].save_all([row(token)])
        channel.owed_wake_tick(now=1000.0)
        self.assertEqual(channel._test_turns, [])

    def test_a_stalled_row_in_a_foreign_project_gets_no_reminder(self):
        """The stall ladder is the third turn-starter that never goes through routing."""
        member = self._stalled(MINE)
        member.owed_guard_tick(now=1000.0 + 31 * 60)
        self.assertEqual(len(member._test_turns), 1)       # control: a member is reminded

        channel = self._stalled(FOREIGN)
        done = channel.owed_guard_tick(now=1000.0 + 31 * 60)
        self.assertEqual(channel._test_turns, [])
        self.assertIn("not a member", " ".join(done))

    def _stalled(self, members):
        channel = self.channel(members=members)
        channel.config.limits.stall_minutes = 30
        token = channel.topics.context(GROUP, TOPIC)
        channel._test_table[1].save_all([ow.Row(
            kind="fix", debtor=BOT, owes="a new head on #146", item="#146",
            head="c166987", updated_at=1000.0, topic=token)])
        return channel

    def test_a_members_rows_still_wake(self):
        channel = self.channel(members=MINE)
        token = channel.topics.context(GROUP, TOPIC)
        channel._test_table[1].save_all([row(token)])
        channel.owed_wake_tick(now=1000.0)
        self.assertEqual(len(channel._test_turns), 1)
        self.assertEqual(channel._test_notices, [])
        self.assertTrue(channel._test_table[1].load()[0].is_open)

    def test_an_empty_member_list_wakes_nobody(self):
        channel = self.channel(members=None)
        token = channel.topics.context(GROUP, TOPIC)
        channel._test_table[1].save_all([row(token)])
        channel.owed_wake_tick(now=1000.0)
        self.assertEqual(channel._test_turns, [])
        self.assertEqual(len(channel._test_notices), 1)
        self.assertIn("not assigned to project app", channel._test_notices[0][0])

    def _adopting(self, members):
        """A coordinator taking over a former coordinator's hand-off row."""
        channel = self.channel(members=members)
        channel.is_coordinator = lambda **_kw: True
        channel._former_coordinator = "Codex"
        channel._former_at = 1000.0
        channel._adopt_pending = {"*"}
        channel.owed_item_reader = lambda _repo, _label: "open"
        token = channel.topics.context(GROUP, TOPIC)
        channel._test_table[1].save_all([ow.Row(
            kind="handoff", debtor="Codex", item="#549", owes="an answer",
            topic=token, key_extra=token, created_at=900.0)])
        return channel

    def test_a_non_member_coordinator_does_not_take_over_a_peers_row(self):
        member = self._adopting(MINE)
        member.owed_wake_tick(now=1000.0)
        self.assertEqual(len(member._test_turns), 1)      # control: a member coordinator adopts

        channel = self._adopting(FOREIGN)
        channel.owed_wake_tick(now=1000.0)

        self.assertEqual(channel._test_turns, [])
        saved = channel._test_table[1].load()[0]
        self.assertTrue(saved.is_open)
        self.assertEqual(saved.wakes, 0)


class PollTurnMembershipTests(unittest.TestCase):
    def channel(self, **kw):
        adapter = Recording("on it")
        channel = channel_with_table(adapter=adapter, **kw)
        self.addCleanup(channel._test_table[0].cleanup)
        return channel, adapter

    def test_a_poll_notification_for_a_foreign_project_runs_no_turn(self):
        channel, adapter = self.channel()
        result = run(channel.run_transport_turn("CI on #146 is green", GROUP, TOPIC))
        self.assertEqual(adapter.prompts, [])
        self.assertTrue(result.ok)                  # delivered (dropped), not retried
        self.assertEqual(len(channel._test_notices), 1)
        self.assertIn("not assigned to project app", channel._test_notices[0][0])

        run(channel.run_transport_turn("CI on #147 is green", GROUP, TOPIC))
        self.assertEqual(len(channel._test_notices), 1)     # same hour, same topic

    def test_a_members_poll_notification_still_runs(self):
        channel, adapter = self.channel(members={
            "Claudebot": {"roles": ["developer"]},
            "Hermes": {"roles": ["coordinator"]},
        })
        result = run(channel.run_transport_turn("CI on #146 is green", GROUP, TOPIC))
        self.assertEqual(len(adapter.prompts), 1)
        self.assertTrue(result.ok)
        self.assertEqual(channel._test_notices, [])


if __name__ == "__main__":      # pragma: no cover
    unittest.main()
