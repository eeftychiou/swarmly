"""The transport half of waking on news (#163): where a row's debt is, and what holds it.

The decision is a pure function (`owed_wake.plan`); this file pins the half that knows the
world: which chat and thread a row's discussion is, that a topic already running a turn is
held, that what woke whom is written down before the next tick, and that the debtor is a bot
the roster knows -- never ``CI``, which has no turn behind it.
"""

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from swarmly.telegram import owed as ow
from tests.test_telegram_channel import GROUP, make_channel, make_config

BOT = "Hermes"                      # make_config's own alias: the debtor this bot can act on
PEER = "Codex"                      # a configured peer: its debts are not this bot's to wake


def bot_row(**fields):
    """One head-bound row with the fields these tests all need, so each names only its own."""
    fields.setdefault("kind", "verdict")
    fields.setdefault("item", "#146")
    fields.setdefault("debtor", BOT)
    fields.setdefault("owes", "a verdict on c166987")
    fields.setdefault("head", "c166987")
    return ow.Row(**fields)


def channel_with_table(*, role=None):
    """A channel whose table is a temp dir and whose bus root is one too.

    The bus root matters: a channel with no bus root reads *this checkout's* lease and round
    state, so a test would see the developer's own files (the rule #190 set for test channels).
    """
    overrides = {"agent": {"role": role}} if role else {}
    bus = TemporaryDirectory()
    overrides["fallback"] = {"gitbus_root": bus.name, "gitbus_ref": ""}
    channel = make_channel(make_config(**overrides))
    channel._test_bus = bus
    channel.bot = object()
    directory = TemporaryDirectory()
    store = ow.OwedStore("Hermes", state_dir=Path(directory.name), clock=lambda: 1000.0)
    channel.owed_store = lambda: store
    channel._test_table = (directory, store)
    turns = []
    channel._run_own_task = lambda text, chat, thread, name: turns.append(
        (text, chat, thread, name))
    channel._test_turns = turns
    notices = []
    channel._post_notice = lambda text, chat, thread: notices.append((text, chat, thread))
    channel._test_notices = notices
    return channel


class TestWhereTheWakeGoes(unittest.TestCase):

    def channel(self):
        channel = channel_with_table()
        self.addCleanup(channel._test_table[0].cleanup)
        return channel

    def open_row(self, channel, **fields):
        fields.setdefault("observed", "green")
        row = bot_row(**fields)
        channel._test_table[1].save_all([row])
        return row

    def test_a_row_wakes_in_the_discussion_it_names(self):
        channel = self.channel()
        channel.topics.remember(GROUP, 5122, "round 5")
        token = channel.topics.context(GROUP, 5122)
        self.open_row(channel, topic=token, woken="pending")
        told = channel.owed_wake_tick(now=1000.0)
        self.assertEqual(len(channel._test_turns), 1)
        text, chat_id, thread_id, name = channel._test_turns[0]
        self.assertEqual((chat_id, thread_id), (GROUP, 5122))
        self.assertEqual(name, "round 5")
        self.assertIn("pending to green", text)         # the delta, not "check again"
        self.assertIn("Owed-row wake", text)
        self.assertTrue(told)                           # and the tick says what it did

    def test_a_row_with_no_discussion_wakes_in_general(self):
        channel = self.channel()
        self.open_row(channel, topic="")
        channel.owed_wake_tick(now=1000.0)
        self.assertEqual([(chat, thread) for _t, chat, thread, _n in channel._test_turns],
                         [(GROUP, None)])

    def test_a_token_this_bot_cannot_place_wakes_nobody(self):
        channel = self.channel()
        self.open_row(channel, topic="tg-999999")
        done = channel.owed_wake_tick(now=1000.0)
        self.assertEqual(channel._test_turns, [])
        self.assertIn("no discussion to wake in", " ".join(done))

    def test_a_ci_row_wakes_nobody(self):
        """CI owes a result and has no turn to start: observed, never woken (#163 review)."""
        channel = self.channel()
        channel.topics.remember(GROUP, 5122, "round 5")
        token = channel.topics.context(GROUP, 5122)
        ci = ow.Row(kind="ci", item="#146", debtor=ow.CI, owes="a result on c166987",
                    head="c166987", observed="green", woken="pending", topic=token)
        channel._test_table[1].save_all([ci])
        self.assertEqual(channel.owed_wake_tick(now=1000.0), [])
        self.assertEqual(channel._test_turns, [])

    def test_a_peers_debt_wakes_nobody_here(self):
        """The table folds every writer's documents: a peer's row must not start my turn.

        Waking it here would run *my* turn about *their* debt, and write `woken` on the shared
        row before the debtor ever saw the news (#163 review).
        """
        channel = self.channel()
        channel.topics.remember(GROUP, 5122, "round 5")
        token = channel.topics.context(GROUP, 5122)
        self.open_row(channel, debtor=PEER, topic=token, woken="pending")
        done = channel.owed_wake_tick(now=1000.0)
        self.assertEqual(channel._test_turns, [])
        self.assertIn(f"owed by {PEER}, not me", " ".join(done))
        # ... and nothing was consumed: the row is still news for the bot that owes it.
        kept = channel._test_table[1].load()[0]
        self.assertEqual((kept.woken, kept.wakes), ("pending", 0))

    def test_a_debtor_off_the_roster_wakes_nobody(self):
        channel = self.channel()
        self.open_row(channel, debtor="Stranger", topic="")   # nobody this swarm knows
        self.assertEqual(channel.owed_wake_tick(now=1000.0), [])
        self.assertEqual(channel._test_turns, [])


class TestCoordinatorNextStepParsing(unittest.TestCase):

    def test_tick_starts_self_step_and_closes_it(self):
        channel = channel_with_table(role="coordinator")
        self.addCleanup(channel._test_table[0].cleanup)
        channel.is_coordinator = lambda **_kwargs: True
        channel.topics.remember(GROUP, 5122, "round 5")
        token = channel.topics.context(GROUP, 5122)
        row = ow.self_step_row(debtor="Codex", step="inspect topic B", topic=token,
                               at=1000.0)
        channel._test_table[1].save_all([row])
        done = channel.owed_wake_tick(now=1000.0)
        saved = channel._test_table[1].load()[0]
        self.assertEqual(len(channel._test_turns), 1)
        self.assertIn("inspect topic B", channel._test_turns[0][0])
        self.assertIn("woke Codex", " ".join(done))
        self.assertEqual((saved.state, saved.closed_by),
                         (ow.CLOSED, "the declared step started"))

    def test_next_step_line_is_consumed_and_saved_for_its_topic(self):
        channel = channel_with_table(role="coordinator")
        self.addCleanup(channel._test_table[0].cleanup)
        channel.is_coordinator = lambda **_kwargs: True
        channel.topics.remember(GROUP, 5122, "round 5")
        from tests.test_telegram_channel import event
        said = channel.apply_next_step_lines("Working.\nNEXT_STEP: inspect topic B", event(
            "reply", chat_id=GROUP, thread_id=5122))
        rows = channel._test_table[1].load()
        self.assertIn("Next step recorded", said)
        self.assertNotIn("NEXT_STEP:", said)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].item, "")
        self.assertEqual(rows[0].topic, channel.topics.context(GROUP, 5122))


class TestNoNewsNoTurnInTheTransport(unittest.TestCase):

    def channel(self):
        channel = channel_with_table()
        self.addCleanup(channel._test_table[0].cleanup)
        channel.topics.remember(GROUP, 5122, "round 5")
        row = bot_row(topic=channel.topics.context(GROUP, 5122), observed="green")
        channel._test_table[1].save_all([row])
        return channel, row

    def test_the_same_news_wakes_once(self):
        channel, _row = self.channel()
        channel.owed_wake_tick(now=1000.0)
        self.assertEqual(len(channel._test_turns), 1)
        # The wake is written to the row, so the next tick sees no news -- even after a
        # restart, which is the same table read fresh.
        channel.owed_wake_tick(now=1060.0)
        self.assertEqual(len(channel._test_turns), 1)
        self.assertEqual(channel._test_table[1].load()[0].woken, "green")

    def test_a_wake_nobody_acts_on_reaches_the_admin(self):
        """The whole path, through the saved table -- not a hand-seeded ``wakes``."""
        from swarmly.telegram.owed_wake import WAKE_GRACE
        channel = channel_with_table(role="coordinator")
        self.addCleanup(channel._test_table[0].cleanup)
        # An escalation is the coordinator's to post, and who that is comes from the lease. The
        # bus root here is a temp dir, so the lease is named rather than read.
        channel.current_coordinator = lambda *a, **k: "Hermes"
        channel.topics.remember(GROUP, 5122, "round 5")
        row = bot_row(topic=channel.topics.context(GROUP, 5122), observed="green")
        channel._test_table[1].save_all([row])
        channel.owed_wake_tick(now=1000.0)                       # news: one turn
        channel.owed_wake_tick(now=1000.0 + WAKE_GRACE + 1)      # ignored: one nudge
        self.assertEqual(len(channel._test_turns), 2)
        self.assertEqual(channel._test_table[1].load()[0].wakes, 2)
        channel.owed_wake_tick(now=1000.0 + 2 * WAKE_GRACE + 2)  # still ignored: the admin
        self.assertEqual(len(channel._test_turns), 2)          # escalation is a notice, not a turn
        self.assertEqual(len(channel._test_notices), 1)
        self.assertIn("owed row needs you", channel._test_notices[0][0])
        self.assertIn("/owed close", channel._test_notices[0][0])
        self.assertTrue(channel._test_table[1].load()[0].escalated)

    def test_closed_rows_wake_nobody(self):
        channel, row = self.channel()
        row.state = ow.CLOSED
        channel._test_table[1].save_all([row])
        self.assertEqual(channel.owed_wake_tick(now=1000.0), [])
        self.assertEqual(channel._test_turns, [])


class TestTakingOverAFrozenOrFormerCoordinatorsRows(unittest.TestCase):
    """#549 review: adoption through the real store and the transport's wake path.

    A ``handoff``/``progress``/``merge`` row has no observed value, and once the former
    coordinator had woken it its news looked spent -- ``plan`` dropped both before the
    transport could take the row over. This is the path the earlier synthetic test missed.
    """

    def channel(self, *, pending=True):
        channel = channel_with_table(role="coordinator")
        self.addCleanup(channel._test_table[0].cleanup)
        from swarmly.telegram.config import ProjectSettings
        channel.config.projects = {"p": ProjectSettings(key="p", repo="owner/repo", cwd=".", topics=[])}
        channel.owed_item_reader = lambda _repo, _label: "open"
        channel.is_coordinator = lambda **_kwargs: True
        channel._former_coordinator = "Codex"
        channel._former_at = 1000.0
        channel._adopt_pending = {"*"} if pending else set()
        channel.topics.remember(GROUP, 5122, "round 5")
        return channel

    def open_row(self, channel, kind, **fields):
        here = channel.topics.context(GROUP, 5122)
        fields.setdefault("debtor", "Codex")
        fields.setdefault("item", "#549")
        fields.setdefault("owes", "an answer" if kind == "handoff" else "a next step")
        fields.setdefault("topic", here)
        fields.setdefault("key_extra", here)
        fields.setdefault("created_at", 900.0)      # before the fixture's takeover_at
        row = ow.Row(kind=kind, **fields)
        channel._test_table[1].save_all([row])
        return row

    def test_an_unobserved_hand_off_wakes_on_the_takeover_tick(self):
        channel = self.channel()
        self.open_row(channel, "handoff")
        done = channel.owed_wake_tick(now=1000.0)
        self.assertEqual(len(channel._test_turns), 1)
        self.assertIn("taken over from Codex", channel._test_turns[0][0])
        self.assertIn("woke Codex", " ".join(done))
        saved = channel._test_table[1].load()[0]
        self.assertEqual(saved.wakes, 1)
        self.assertFalse(channel._adopt_pending)               # the takeover tick is spent
        self.assertEqual(channel.owed_wake_tick(now=1060.0), [])
        self.assertEqual(len(channel._test_turns), 1)          # not a wake every beat

    def test_a_row_the_former_coordinator_woke_wakes_again_at_the_takeover(self):
        channel = self.channel()
        self.open_row(channel, "progress", item="#549", wakes=2, woken_at=900.0,
                      escalated=True)
        channel.owed_wake_tick(now=1000.0)
        self.assertEqual(len(channel._test_turns), 1)
        saved = channel._test_table[1].load()[0]
        self.assertEqual((saved.wakes, saved.escalated), (1, False))   # a fresh count

    def test_an_ordinary_tick_does_not_force_a_respent_wake(self):
        channel = self.channel(pending=False)
        self.open_row(channel, "handoff", woken="", wakes=1, woken_at=1000.0)
        self.assertEqual(channel.owed_wake_tick(now=1060.0), [])
        self.assertEqual(channel._test_turns, [])              # grace still running

    def test_the_coordinators_own_self_step_is_not_adopted(self):
        """#549 review: a ``self:`` row is the coordinator's own step, not inherited work."""
        channel = self.channel()
        here = channel.topics.context(GROUP, 5122)
        step = ow.self_step_row(debtor="Hermes", step="inspect topic B", topic=here, at=900.0)
        step.woken = "due"                                    # claimed once already
        step.wakes = 1
        step.woken_at = 0.0                                   # long past the grace
        channel._test_table[1].save_all([step])
        self.assertEqual(channel.owed_wake_tick(now=1000.0), [])
        self.assertEqual(channel._test_turns, [])
        self.assertTrue(channel._test_table[1].load()[0].is_open)

    def test_a_peer_self_step_is_adopted_and_started(self):
        """A peer's declared NEXT_STEP is inherited work: the coordinator starts it once."""
        channel = self.channel()
        here = channel.topics.context(GROUP, 5122)
        step = ow.self_step_row(debtor="Codex", step="inspect topic B", topic=here, at=900.0)
        channel._test_table[1].save_all([step])
        channel.owed_wake_tick(now=1000.0)
        self.assertEqual(len(channel._test_turns), 1)
        self.assertIn("inspect topic B", channel._test_turns[0][0])
        self.assertIn("taken over from Codex", channel._test_turns[0][0])
        saved = channel._test_table[1].load()[0]
        self.assertEqual((saved.state, saved.closed_by),
                         (ow.CLOSED, "the declared step started"))

    def test_a_former_coordinators_post_takeover_row_is_not_adopted(self):
        """#549 review: adoption is bounded by the takeover. A row the resumed peer opens in
        its new role is the peer's, not the coordinator's to wake."""
        channel = self.channel()
        channel.topics.remember(GROUP, 5123, "round 6")
        here, later = (channel.topics.context(GROUP, 5122),
                       channel.topics.context(GROUP, 5123))
        old = ow.Row(kind="handoff", debtor="Codex", item="#549", owes="an answer",
                     topic=here, key_extra=here, created_at=900.0)
        new = ow.Row(kind="progress", debtor="Codex", item="#550", owes="a next step",
                     topic=later, key_extra=later, created_at=1200.0)
        channel._test_table[1].save_all([old, new])
        channel.owed_wake_tick(now=1100.0)
        self.assertEqual(len(channel._test_turns), 1)         # only the pre-takeover row
        saved = {row.kind: row for row in channel._test_table[1].load()}
        self.assertEqual(saved["handoff"].wakes, 1)
        self.assertEqual((saved["progress"].wakes, saved["progress"].woken), (0, ""))
        channel.owed_wake_tick(now=1300.0)
        self.assertEqual(len(channel._test_turns), 1)         # and the later row stays theirs

    def test_an_adoption_batch_over_the_cap_keeps_its_forced_wakes(self):
        """#549 review: a row deferred by the per-tick cap must not lose adopt_now and wait
        out the 600 s grace or escalate to the admin."""
        from swarmly.telegram.owed_wake import MAX_WAKES_PER_TICK
        channel = self.channel()
        rows = []
        for thread in (5122, 5123, 5124):
            channel.topics.remember(GROUP, thread, f"round {thread}")
            token = channel.topics.context(GROUP, thread)
            rows.append(ow.Row(kind="handoff", debtor="Codex", item="#549",
                               owes="an answer", topic=token, key_extra=token,
                               created_at=900.0, wakes=1, woken_at=900.0))
        channel._test_table[1].save_all(rows)
        channel.owed_wake_tick(now=1000.0)
        self.assertEqual(len(channel._test_turns), MAX_WAKES_PER_TICK)
        self.assertEqual(len(channel._adopt_pending), 1)      # the deferred row is kept
        channel.owed_wake_tick(now=1060.0)                    # well inside WAKE_GRACE
        self.assertEqual(len(channel._test_turns), 3)         # ... and is woken at once
        self.assertFalse(channel._adopt_pending)


class TestFormerCoordinatorState(unittest.TestCase):
    """#549 review: the former holder, its takeover time and deferred ids survive a restart."""

    def test_takeover_scope_and_deferred_ids_reload(self):
        from tests.test_telegram_channel import make_channel, make_config
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        config = make_config(agent={"role": "coordinator"},
                             fallback={"gitbus_root": str(Path(tmp.name) / "bus"),
                                       "gitbus_ref": ""})
        config.source_path = Path(tmp.name) / "agent.local.yaml"
        one = make_channel(config)
        one._set_former_coordinator("Codex", takeover_at=1000.0)
        one._adopt_pending = {"progress:#549::Codex"}
        one._save_former_coordinator()

        two = make_channel(config)
        self.assertEqual(two._former_coordinator, "Codex")
        self.assertEqual(two._former_at, 1000.0)
        self.assertEqual(two._adopt_pending, {"progress:#549::Codex"})


class TestTheBusyHoldAndTheBudget(unittest.TestCase):

    def channel(self):
        channel = channel_with_table()
        self.addCleanup(channel._test_table[0].cleanup)
        channel.topics.remember(GROUP, 5122, "round 5")
        return channel

    def open_row(self, channel, item, debtor=BOT, observed="green", thread=5122):
        channel.topics.remember(GROUP, thread, f"topic {thread}")
        token = channel.topics.context(GROUP, thread)
        channel._test_table[1].save_all([bot_row(item=item, debtor=debtor, topic=token,
                                                 observed=observed)])

    def test_a_busy_topic_holds_the_wake_and_keeps_it_armed(self):
        """#160 applies to these wakes too: a turn already running here is not queued behind."""
        channel = self.channel()
        self.open_row(channel, "#146")
        channel._busy_since[(GROUP, 5122)] = 990.0
        done = channel.owed_wake_tick(now=1000.0)
        self.assertEqual(channel._test_turns, [])
        self.assertIn("held: turn running", " ".join(done))
        self.assertEqual(channel._test_table[1].load()[0].woken, "")   # still news, later
        # ... and once that turn ends the same row wakes.
        channel._busy_since.clear()
        channel.owed_wake_tick(now=1060.0)
        self.assertEqual(len(channel._test_turns), 1)

    def test_one_tick_starts_at_most_the_budget(self):
        channel = self.channel()
        from swarmly.telegram.owed_wake import MAX_WAKES_PER_TICK
        for index in range(MAX_WAKES_PER_TICK + 2):
            self.open_row(channel, f"#{500 + index}", thread=5200 + index)
        done = channel.owed_wake_tick(now=1000.0)
        self.assertEqual(len(channel._test_turns), MAX_WAKES_PER_TICK)
        self.assertIn("wake budget", " ".join(done))
        # The rows it did not reach are still news: the next tick picks them up.
        channel.owed_wake_tick(now=1060.0)
        self.assertEqual(len(channel._test_turns), MAX_WAKES_PER_TICK + 2)

    def test_only_one_turn_per_topics_per_tick(self):
        channel = self.channel()
        self.open_row(channel, "#146")
        self.open_row(channel, "#147")
        done = channel.owed_wake_tick(now=1000.0)
        self.assertEqual(len(channel._test_turns), 1)      # one turn, not two in one topic
        self.assertIn("held: turn running", " ".join(done))


class TestAnEscalationWakesTheAdminOnce(unittest.TestCase):

    def test_only_the_coordinator_posts_an_escalation(self):
        """One voice to the admin: the coordinator's. Everyone else holds the row."""
        channel = channel_with_table()
        self.addCleanup(channel._test_table[0].cleanup)
        stalled = bot_row(observed="green", woken="green", wakes=2, topic="")
        channel._test_table[1].save_all([stalled])
        done = channel.owed_wake_tick(now=1000.0)
        self.assertEqual(channel._test_turns, [])
        self.assertIn("the coordinator's to post", " ".join(done))
        self.assertFalse(channel._test_table[1].load()[0].escalated)   # still owed, not spent

    def test_an_escalation_goes_to_general_and_never_repeats(self):
        channel = channel_with_table(role="coordinator")
        self.addCleanup(channel._test_table[0].cleanup)
        channel.current_coordinator = lambda *a, **k: "Hermes"
        channel.topics.remember(GROUP, 5122, "round 5")
        token = channel.topics.context(GROUP, 5122)
        row = bot_row(topic=token, observed="green", woken="green", wakes=2)
        channel._test_table[1].save_all([row])
        channel.owed_wake_tick(now=1000.0)
        self.assertEqual(channel._test_turns, [])
        self.assertEqual(len(channel._test_notices), 1)
        text, chat_id, thread_id = channel._test_notices[0]
        self.assertIn("owed row needs you", text)
        self.assertIn("/owed close", text)
        self.assertIn("/project disable", text)
        # The admin is spoken to in General, not in the discussion the debt lives in.
        self.assertEqual((chat_id, thread_id), (GROUP, None))
        # Marked, so it never comes back.
        self.assertEqual(channel.owed_wake_tick(now=1060.0), [])
        self.assertEqual(len(channel._test_notices), 1)
        self.assertTrue(channel._test_table[1].load()[0].escalated)
