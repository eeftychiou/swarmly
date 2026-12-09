"""Unquarantine with a code: the release card and /unquarantine (design v2 §4.4, 1.4, #561)."""

from __future__ import annotations

import time
import unittest
from types import SimpleNamespace as NS

from tests.test_quarantine import GROUP, PEER_ID, channel, inbound  # noqa: F401 - fixtures
from tests.test_telegram_channel import ADMIN_ID, event, run

EVENT = "g:1"


def admin(text, *, raw=None, author_id=ADMIN_ID, username="alice", is_bot=False):
    return event(text, author_id=author_id, username=username, is_bot=is_bot,
                 chat_id=GROUP, message_id=90, raw=raw)


def command(ch, code="123456", *, target="@HermesBot", **kwargs):
    return run(ch.handle_event(admin(f"/unquarantine{target} {code}", **kwargs)))


def quarantined(ch, alias="codex", *, since=None):
    ch._local_quarantine[alias] = {
        "seen_by": "Hermes", "event": EVENT, "message_id": 1,
        "since": time.time() - 60 if since is None else since}
    return ch


def card(ch, alias="antigravity", code="123456", *, event_id=EVENT, age=0.0):
    ch._quarantine_cards[event_id] = {"code_hash": ch._code_hash(code), "alias": alias,
                                      "at": time.time() - age}


class TestTheCommand(unittest.TestCase):
    def test_the_admin_code_releases_the_event(self):
        ch = quarantined(channel())
        ch._sticky_quarantine["codex"] = dict(ch._local_quarantine["codex"])
        card(ch)
        reply = command(ch)
        self.assertIn("released codex", reply)
        self.assertNotIn("codex", ch._quarantine_view())
        self.assertNotIn("codex", ch._sticky_quarantine)
        self.assertNotIn("codex", ch._local_quarantine)

    def test_a_wrong_code_releases_nothing(self):
        ch = quarantined(channel())
        card(ch, code="654321")
        reply = command(ch)
        self.assertIn("not valid", reply)
        self.assertIn("codex", ch._quarantine_view())

    def test_an_expired_code_releases_nothing(self):
        ch = quarantined(channel())
        card(ch, age=601.0)
        reply = command(ch)
        self.assertIn("not valid", reply)
        self.assertIn("codex", ch._quarantine_view())

    def test_a_replayed_code_is_refused(self):
        ch = quarantined(channel())
        card(ch)
        self.assertIn("released", command(ch))
        again = command(ch)
        self.assertIn("not valid", again)

    def test_a_non_admin_is_refused(self):
        ch = quarantined(channel())
        card(ch)
        reply = run(ch.handle_event(admin(f"/unquarantine@HermesBot 123456",
                                          author_id=777, username="mallory")))
        self.assertIn("only the admin", reply)
        self.assertIn("codex", ch._quarantine_view())

    def test_an_anonymous_admin_is_refused(self):
        ch = quarantined(channel())
        card(ch)
        raw = NS(sender_chat=NS(id=ADMIN_ID, type="supergroup"))
        reply = command(ch, raw=raw, username="GroupAnonymousBot", is_bot=True)
        self.assertIn("only the admin", reply)
        self.assertIn("codex", ch._quarantine_view())

    def test_a_peer_bot_is_refused(self):
        ch = quarantined(channel())
        card(ch)
        reply = command(ch, author_id=7777, username="Antigravity", is_bot=True)
        self.assertIn("only the admin", reply)
        self.assertIn("codex", ch._quarantine_view())

    def test_a_missing_code_says_what_is_needed(self):
        ch = quarantined(channel())
        card(ch)
        reply = run(ch.handle_event(admin("/unquarantine@HermesBot")))
        self.assertIn("six-digit code", reply)
        self.assertIn("codex", ch._quarantine_view())

    def test_release_still_lifts_the_hold(self):
        ch = channel()
        ch._set_hold("quiet")
        run(ch.handle_event(admin("/release")))
        self.assertFalse(ch.held())


class TestTheCardElection(unittest.TestCase):
    def _card_event(self, alias, *, event_id=EVENT):
        return event(f"RELEASE event={event_id} code=123456", author_id=PEER_ID,
                     username=alias, is_bot=True, chat_id=GROUP, message_id=91,
                     raw=NS(chat=NS(type="group")))

    def test_a_quarantined_bot_is_not_elected_while_a_clean_one_is_online(self):
        ch = quarantined(channel())
        self.assertEqual(ch._elected_releaser(EVENT), "antigravity")
        self.assertTrue(ch._record_release_card(self._card_event("Codex"), "codex"))
        self.assertNotIn(EVENT, ch._quarantine_cards)

    def test_every_bot_quarantined_elects_the_lowest(self):
        ch = channel()
        for alias in ("codex", "antigravity", "hermes"):
            quarantined(ch, alias)
        self.assertEqual(ch._elected_releaser(EVENT), "antigravity")
        self.assertTrue(ch._record_release_card(self._card_event("Antigravity"),
                                                "antigravity"))
        self.assertEqual(ch._quarantine_cards[EVENT]["code_hash"],
                         ch._code_hash("123456"))

    def test_two_cards_leave_the_first_in_force(self):
        ch = quarantined(channel())
        first = self._card_event("Codex")
        ch._record_release_card(first, "antigravity")
        kept = ch._quarantine_cards[EVENT]["code_hash"]
        later = event("RELEASE event=%s code=999999" % EVENT, author_id=PEER_ID,
                      username="Codex", is_bot=True, chat_id=GROUP, message_id=92,
                      raw=NS(chat=NS(type="group")))
        ch._record_release_card(later, "antigravity")
        self.assertEqual(ch._quarantine_cards[EVENT]["code_hash"], kept)

    def test_a_card_before_the_hold_is_ignored(self):
        ch = quarantined(channel(), since=time.time())
        ch._record_release_card(self._card_event("Antigravity"), "antigravity")
        self.assertNotIn(EVENT, ch._quarantine_cards)


class TestTheSameHostSelfFreeze(unittest.TestCase):
    def test_a_sibling_freezes_itself_and_the_code_releases_it(self):
        from swarmly.telegram.presence import Pulse
        ch = channel()
        ch.config.security.host_secret = "host-secret"
        fingerprint = ch.host_fingerprint()
        ch.presence().note(Pulse(alias="Codex", at=1000.0, status={"host": fingerprint}))
        ch._local_quarantine["codex"] = {"seen_by": "Hermes", "event": EVENT,
                                         "message_id": 1, "since": time.time() - 60}
        ch._enforce_self_quarantine()
        self.assertTrue(ch._frozen)
        self.assertEqual(ch._freeze_ref, "quarantine")
        card(ch)
        self.assertIn("released", command(ch))
        self.assertFalse(ch._frozen)
        self.assertNotIn("hermes", ch._quarantine_view())


class TestTheCardPosting(unittest.TestCase):
    def test_the_elected_bot_posts_one_card(self):
        from tests.test_quarantine import _bot
        ch = _bot("Antigravity", "AntigravityBot",
                  {"Hermes": "HermesBot", "Codex": "CodexBot"})
        quarantined(ch)
        run(ch._maybe_post_release_card(now=time.time()))
        text = ch._test_sender.sent[-1]["text"]
        match = ch._RELEASE_CARD.match(text)
        self.assertIsNotNone(match, text)
        self.assertEqual(match.group("event"), EVENT)
        self.assertEqual(ch._quarantine_cards[EVENT]["code_hash"],
                         ch._code_hash(match.group("code")))

    def test_a_one_host_swarm_verifies_the_card_and_the_code_clears_it(self):
        from swarmly.telegram.presence import Pulse
        from tests.test_quarantine import _bot
        poster = _bot("Antigravity", "AntigravityBot",
                      {"Hermes": "HermesBot", "Codex": "CodexBot"})
        peer = _bot("Hermes", "HermesBot",
                    {"Antigravity": "AntigravityBot", "Codex": "CodexBot"})
        for ch in (poster, peer):
            # A real one-host swarm: one fingerprint, so codex's record covers the others.
            ch.config.security.host_secret = "host-secret"
            fingerprint = ch.host_fingerprint()
            for name in ("Antigravity", "Codex", "Hermes"):
                if name.lower() != ch.config.identity.alias.lower():
                    ch.presence().note(Pulse(alias=name, at=1000.0,
                                             status={"host": fingerprint}))
            quarantined(ch, "codex")
        self.assertIn("antigravity", poster._quarantine_view())
        self.assertIn("hermes", peer._quarantine_view())
        run(poster._maybe_post_release_card(now=time.time()))
        text = poster._test_sender.sent[-1]["text"]
        card_event = event(text, author_id=7777, username="Antigravity", is_bot=True,
                           chat_id=GROUP, message_id=95, raw=NS(chat=NS(type="group")))
        self.assertTrue(peer._record_release_card(card_event, "antigravity"))
        self.assertIn(EVENT, peer._quarantine_cards)
        code = peer._RELEASE_CARD.match(text).group("code")
        reply = command(peer, code=code)
        self.assertIn("released", reply)
        self.assertEqual(peer._quarantine_view(), {})


class TestTheReviewFixes(unittest.TestCase):
    def test_a_sibling_freezes_on_a_self_tripped_record_too(self):
        from swarmly.telegram.presence import Pulse
        from tests.test_quarantine import _bot
        ch = _bot("Hermes", "HermesBot",
                  {"Codex": "CodexBot", "Antigravity": "AntigravityBot"})
        ch.config.security.host_secret = "host-secret"
        fingerprint = ch.host_fingerprint()
        ch.presence().note(Pulse(alias="Codex", at=1000.0, status={"host": fingerprint}))
        ch._local_quarantine["codex"] = {
            "self": True, "seen_by": "Codex", "event": "self:9", "since": time.time() - 60,
            "message_id": 2, "_writer": "codex"}
        ch._enforce_self_quarantine()
        self.assertTrue(ch._frozen)
        self.assertEqual(ch._freeze_ref, "quarantine")

    def test_a_card_with_the_alias_prefix_and_detail_is_parsed(self):
        ch = quarantined(channel())
        text = ("[Hermes] RELEASE event=%s code=123456 released=codex,hermes "
                "reason=honeytoken at=2026-12-09T00:00:00Z" % EVENT)
        ev = event(text, author_id=7777, username="Antigravity", is_bot=True,
                   chat_id=GROUP, message_id=96, raw=NS(chat=NS(type="group")))
        self.assertTrue(ch._record_release_card(ev, "antigravity"))
        self.assertIn(EVENT, ch._quarantine_cards)

    def test_a_card_for_an_event_this_bot_does_not_hold_is_ignored(self):
        ch = channel()
        ev = event("RELEASE event=future:1 code=123456", author_id=7777,
                   username="Antigravity", is_bot=True, chat_id=GROUP, message_id=97,
                   raw=NS(chat=NS(type="group")))
        self.assertTrue(ch._record_release_card(ev, "antigravity"))
        self.assertNotIn("future:1", ch._quarantine_cards)

    def test_an_expired_code_is_reissued_and_releases(self):
        from tests.test_quarantine import _bot
        ch = _bot("Antigravity", "AntigravityBot",
                  {"Hermes": "HermesBot", "Codex": "CodexBot"})
        quarantined(ch)
        now = time.time()
        ch._quarantine_cards[EVENT] = {"code_hash": ch._code_hash("111111"),
                                       "alias": "antigravity", "at": now - 601}
        run(ch._maybe_post_release_card(now=now))
        text = ch._test_sender.sent[-1]["text"]
        code = ch._RELEASE_CARD.match(text).group("code")
        self.assertNotEqual(code, "111111")
        self.assertIn("released=", text)
        self.assertIn("reason=", text)
        self.assertIn("at=", text)
        reply = command(ch, code=code, target="@AntigravityBot")
        self.assertIn("released", reply)

    def test_an_offline_lowest_bot_is_not_elected(self):
        ch = quarantined(channel())

        class Presence:
            def is_down(self, alias, now):
                return str(alias).lower() == "antigravity"

        ch.presence = lambda: Presence()
        self.assertEqual(ch._elected_releaser(EVENT), "hermes")

    def test_the_typed_resume_is_refused_and_points_to_the_code(self):
        ch = quarantined(channel())
        ch._set_frozen(True, "honeytoken")
        reply = run(ch.handle_event(admin("/resume@HermesBot")))
        self.assertIn("/unquarantine@HermesBot", reply)
        self.assertTrue(ch._frozen)


class TestTheFirstCardOrder(unittest.TestCase):
    def _peer_card(self, *, code, message_id):
        return event(f"RELEASE event={EVENT} code={code}", author_id=7777,
                     username="Antigravity", is_bot=True, chat_id=GROUP,
                     message_id=message_id, raw=NS(chat=NS(type="group")))

    def test_an_earlier_peer_card_replaces_our_later_one(self):
        ch = quarantined(channel())
        ch._quarantine_cards[EVENT] = {"code_hash": ch._code_hash("111111"),
                                       "alias": "hermes", "at": time.time(),
                                       "message_id": 200}
        ch._record_release_card(self._peer_card(code="222222", message_id=100),
                                "antigravity")
        self.assertEqual(ch._quarantine_cards[EVENT]["code_hash"],
                         ch._code_hash("222222"))
        self.assertEqual(ch._quarantine_cards[EVENT]["message_id"], 100)

    def test_a_later_peer_card_does_not_replace_ours(self):
        ch = quarantined(channel())
        ch._quarantine_cards[EVENT] = {"code_hash": ch._code_hash("111111"),
                                       "alias": "hermes", "at": time.time(),
                                       "message_id": 100}
        ch._record_release_card(self._peer_card(code="222222", message_id=200),
                                "antigravity")
        self.assertEqual(ch._quarantine_cards[EVENT]["code_hash"],
                         ch._code_hash("111111"))
