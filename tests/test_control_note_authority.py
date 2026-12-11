"""Authority tiers on the CONTROL-note path (dashboard v2 §4.2, issue #558).

These tests enter where production does: a machine NOTE from a bot, through
``handle_event`` and ``_handle_machine_event``. They deliberately do not import
``swarmly.telegram.authority`` so the same file can be run against the parent commit
(the Red step); the pure table is covered in ``test_authority.py``.
"""

from __future__ import annotations

import time
import unittest
from types import SimpleNamespace as NS

from swarmly.telegram import control_press as cp
from tests.test_telegram_channel import ADMIN_ID, event, make_channel, make_config, run

GROUP = -1001234567890
DESK_ID = 4242
PEER_ID = 5555
NOW = time.time()


def note(action: str, target: str = "Hermes", by: int = ADMIN_ID, value: str = "") -> str:
    body = cp.PressPolicy.log_line(action, target, str(by), NOW, done=True, value=value)
    return f"[A2A v1.1] NOTE to=* intent=CONTROL ref=t\n\n{body}"


def channel(*, desk=DESK_ID):
    overrides = {"adapter": {"type": "echo", "cwd": "/tmp"}}
    if desk is not None:
        overrides["desk"] = {"user_id": desk}
    cfg = make_config(**overrides)
    return make_channel(cfg)


def apply(channel, text, *, author_id, username="Codex", is_bot=True):
    return run(channel.handle_event(event(text, author_id=author_id, username=username,
                                          is_bot=is_bot, message_id=hash(text) % 10000 + 1)))


class TestTheDeskCanCommandTiersZeroToTwo(unittest.TestCase):
    def test_a_desk_note_lifts_a_pause(self):
        channel_ = channel()
        channel_._set_frozen(True, "pause")
        apply(channel_, note("bot.resume"), author_id=DESK_ID, username="DeskBot")
        self.assertFalse(channel_._frozen)                    # parent: unknown sender, stays

    def test_a_desk_note_pauses_a_bot(self):
        channel_ = channel()
        apply(channel_, note("bot.pause"), author_id=DESK_ID, username="DeskBot")
        self.assertTrue(channel_._frozen)
        self.assertEqual(channel_._freeze_ref, "pause")

    def test_desk_unset_grants_no_desk_authority(self):
        channel_ = channel(desk=None)
        channel_._set_frozen(True, "pause")
        apply(channel_, note("bot.resume"), author_id=DESK_ID, username="DeskBot")
        self.assertTrue(channel_._frozen)


class TestAPeerCanOnlyStop(unittest.TestCase):
    def test_a_peer_note_cannot_lift_a_pause(self):
        channel_ = channel()
        channel_._set_frozen(True, "pause")
        apply(channel_, note("bot.resume"), author_id=PEER_ID)
        self.assertTrue(channel_._frozen)                     # parent: known peer, lifts

    def test_a_peer_note_cannot_lift_it_even_with_by_admin(self):
        """``by=`` is a record, never a grant: the sender is the peer."""
        channel_ = channel()
        channel_._set_frozen(True, "pause")
        apply(channel_, note("bot.resume", by=ADMIN_ID), author_id=PEER_ID)
        self.assertTrue(channel_._frozen)                     # parent: by=admin lifted it

    def test_a_peer_note_may_still_stop(self):
        channel_ = channel()
        apply(channel_, note("bot.pause"), author_id=PEER_ID)
        self.assertTrue(channel_._frozen)                     # tier 0: stopping is safe


class TestTheBusAliasIsCapped(unittest.TestCase):
    def test_a_gitbus_note_cannot_lift_a_pause(self):
        channel_ = channel()
        channel_._set_frozen(True, "pause")
        apply(channel_, note("bot.resume"), author_id=None)   # no Telegram from.id: gitbus
        self.assertTrue(channel_._frozen)                     # parent: alias accepted

    def test_a_gitbus_note_may_still_stop(self):
        channel_ = channel()
        apply(channel_, note("bot.pause"), author_id=None)
        self.assertTrue(channel_._frozen)


class TestSpoofedAdminMessages(unittest.TestCase):
    def test_a_channel_post_is_not_the_admin(self):
        channel_ = channel()
        raw = NS(sender_chat=NS(id=GROUP))
        run(channel_.handle_event(event("/pause@HermesBot", author_id=ADMIN_ID,
                                       username="alice", is_bot=False, raw=raw,
                                       message_id=11)))
        self.assertFalse(channel_._frozen)                    # parent: admin by from.id only

    def test_a_forwarded_message_is_not_the_admin(self):
        channel_ = channel()
        raw = NS(forward_origin=object())
        run(channel_.handle_event(event("/pause@HermesBot", author_id=ADMIN_ID,
                                       username="alice", is_bot=False, raw=raw,
                                       message_id=12)))
        self.assertFalse(channel_._frozen)                    # parent: forward still admin


class TestASyntheticHandoverCannotLaunderTierTwo(unittest.TestCase):
    def test_a_synthetic_telegram_handover_is_refused(self):
        """Review #567: the recorded-holder exception must not turn a synthetic UNKNOWN
        into the coordinator's tier 2."""
        channel_ = channel()
        channel_.lease_state = lambda: NS(holder="Claude")
        body = note("swarm.lease", "Hermes").split("\n\n", 1)[1]
        answer = channel_.apply_control_note(
            body, sender="Claude", author_id=PEER_ID, synthetic=True)
        self.assertIn("refused", answer)
        self.assertIn("may not swarm.lease", answer)
        self.assertFalse(channel_.store.claimed if hasattr(channel_, "store") else [])

    def test_a_synthetic_bus_handover_is_refused(self):
        channel_ = channel()
        channel_.lease_state = lambda: NS(holder="Claude")
        body = note("swarm.lease", "Hermes").split("\n\n", 1)[1]
        answer = channel_.apply_control_note(body, sender="Claude", author_id=None,
                                             synthetic=True)
        self.assertIn("refused", answer)
        self.assertIn("may not swarm.lease", answer)


class TestTheCoordinatorRelayIsGone(unittest.TestCase):
    """3.2: the desk carries the admin's presses; the coordinator keeps tier 0 only."""

    def test_a_coordinator_note_cannot_lift_a_pause(self):
        channel_ = channel()
        channel_.current_coordinator = lambda now=None: None
        channel_.named_coordinator = lambda: "Codex"
        channel_._set_frozen(True, "pause")
        apply(channel_, note("bot.resume"), author_id=PEER_ID, username="Codex")
        self.assertTrue(channel_._frozen)

    def test_a_coordinator_note_cannot_change_a_setting(self):
        channel_ = channel()
        channel_.current_coordinator = lambda now=None: None
        channel_.named_coordinator = lambda: "Codex"
        body = note("bot.model", value="opus").split("\n\n", 1)[1]
        answer = channel_.apply_control_note(body, sender="Codex", author_id=PEER_ID)
        self.assertIn("refused", answer)
        self.assertIn("may not bot.model", answer)


class TestAForwardedAdminIsStillAMember(unittest.TestCase):
    """§4.2: a forwarded/via_bot post never grants admin authority, but it is not dropped."""

    def test_a_forwarded_admin_message_still_starts_a_turn(self):
        channel_ = channel()
        raw = NS(forward_origin=object())
        run(channel_.handle_event(event("@HermesBot hello", author_id=ADMIN_ID,
                                       username="alice", is_bot=False, raw=raw,
                                       message_id=31)))
        self.assertTrue(channel_._test_sender.sent, "the forwarded admin message was dropped")

    def test_a_via_bot_admin_message_still_starts_a_turn(self):
        channel_ = channel()
        raw = NS(via_bot=object())
        run(channel_.handle_event(event("@HermesBot hello", author_id=ADMIN_ID,
                                       username="alice", is_bot=False, raw=raw,
                                       message_id=32)))
        self.assertTrue(channel_._test_sender.sent)

    def test_a_sender_chat_admin_message_still_starts_a_turn(self):
        channel_ = channel()
        raw = NS(sender_chat=NS(id=GROUP))
        run(channel_.handle_event(event("@HermesBot hello", author_id=ADMIN_ID,
                                       username="alice", is_bot=False, raw=raw,
                                       message_id=33)))
        self.assertTrue(channel_._test_sender.sent)

    def test_an_unaddressed_forwarded_admin_message_still_starts_a_turn(self):
        channel_ = channel()
        raw = NS(forward_origin=object())
        run(channel_.handle_event(event("hello", author_id=ADMIN_ID, username="alice",
                                       is_bot=False, raw=raw, chat_id=ADMIN_ID,
                                       message_id=34)))
        self.assertTrue(channel_._test_sender.sent, "the forwarded admin message was dropped")


def raw_note(action: str, target: str, by: int = ADMIN_ID) -> str:
    """A CONTROL note with *target* as written, including the empty string (#600's class)."""
    when = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(NOW))
    return (f"[A2A v1.1] NOTE to=* intent=CONTROL ref=t\n\n"
            f"CONTROL {action} target={target} by={by} at={when} state=done")


class TestANoteNeedsARealTarget(unittest.TestCase):
    """W5 (#632): the consumer-side half of #600's "no targetless press".

    Production never writes an empty target (``PressPolicy.log_line`` makes it ``self``, and
    the desk refuses a per-bot press without one). A forged or older note still reaches this
    path, and the reader must never read ``self`` as *itself*: self is the sender's bot, and the
    sender is the desk, which has no agent. These are the words that keep a silent no-op from
    being answered "done".
    """

    def test_an_empty_target_is_not_this_bot(self):
        channel_ = channel()
        apply(channel_, raw_note("bot.pause", ""), author_id=DESK_ID, username="DeskBot")
        self.assertFalse(channel_._frozen)

    def test_self_is_the_senders_bot_never_the_reader(self):
        channel_ = channel()
        apply(channel_, note("bot.pause", target="self"), author_id=DESK_ID,
              username="DeskBot")
        self.assertFalse(channel_._frozen)

    def test_a_named_target_still_lands(self):
        """The positive control: the two refusals above are not a broken channel."""
        channel_ = channel()
        apply(channel_, note("bot.pause", target="Hermes"), author_id=DESK_ID,
              username="DeskBot")
        self.assertTrue(channel_._frozen)


class TestAQuarantinedSenderIsDropped(unittest.TestCase):
    """W5 (#632): a quarantined sender's machine note never reaches the control path.

    ``_handle_machine_event`` drops every machine event from a quarantined alias before the
    CONTROL note is parsed (§4.3). The positive control shows the same note pausing the bot
    when the sender is not quarantined.
    """

    def test_a_quarantined_sender_cannot_stop_this_bot(self):
        channel_ = channel()
        channel_._local_quarantine["codex"] = {"seen_by": "Codex", "self": True}
        apply(channel_, note("bot.pause", target="Hermes"), author_id=PEER_ID,
              username="Codex")
        self.assertFalse(channel_._frozen)

    def test_the_same_note_from_a_live_peer_stops_it(self):
        channel_ = channel()
        apply(channel_, note("bot.pause", target="Hermes"), author_id=PEER_ID,
              username="Codex")
        self.assertTrue(channel_._frozen)
