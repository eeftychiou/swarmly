"""Unquarantine with a code: the release card and /unquarantine (design v2 §4.4, 1.4, #561)."""

from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock
from types import SimpleNamespace as NS

from tests.test_quarantine import GROUP, PEER_ID, channel, inbound  # noqa: F401 - fixtures
from tests.test_telegram_channel import ADMIN_ID, event, make_config, run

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


class TestTheRestartBetweenTripAndRelease(unittest.TestCase):
    """B3: a restart must not strand this bot on a security stop (#573 re-review)."""

    @staticmethod
    def _config(tmp):
        cfg = make_config(state={"dir": tmp})
        cfg.source_path = Path(tmp) / "config.yaml"
        return cfg

    def test_a_code_typed_after_a_restart_still_unfreezes_the_bot(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._config(tmp)
            first = channel(config=cfg)
            first._set_frozen(True, "honeytoken")
            first._self_quarantine_event = "self:9"
            first._sticky_quarantine["hermes"] = {
                "self": True, "seen_by": "Hermes", "event": "self:9",
                "since": time.time() - 60, "message_id": 0, "_writer": "hermes"}
            first._quarantine_cards["self:9"] = {
                "code_hash": first._code_hash("123456"), "alias": "hermes",
                "at": time.time(), "message_id": 90}
            first._save_quarantine()
            second = channel(config=cfg)           # the restart: __init__ loads the state
            second._frozen = True                  # what _restore_freeze_state re-applies
            second._freeze_ref = "honeytoken"
            reply = command(second, code="123456")
            self.assertIn("released", reply)
            self.assertFalse(second._frozen)

    def test_an_old_state_file_without_the_event_still_unfreezes(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._config(tmp)
            first = channel(config=cfg)
            first._set_frozen(True, "honeytoken")
            first._self_quarantine_event = "self:9"
            first._sticky_quarantine["hermes"] = {
                "self": True, "seen_by": "Hermes", "event": "self:9",
                "since": time.time() - 60, "message_id": 0, "_writer": "hermes"}
            first._quarantine_cards["self:9"] = {
                "code_hash": first._code_hash("123456"), "alias": "hermes",
                "at": time.time(), "message_id": 90}
            first._save_quarantine()
            saved = json.loads(first._quarantine_path.read_text(encoding="utf-8"))
            saved.pop("self_event", None)     # a state file written before the event existed
            first._quarantine_path.write_text(json.dumps(saved), encoding="utf-8")
            second = channel(config=cfg)
            second._frozen = True
            second._freeze_ref = "honeytoken"
            reply = command(second, code="123456")
            self.assertIn("released", reply)
            self.assertFalse(second._frozen)

    def test_a_release_saved_just_before_a_crash_is_not_re_frozen(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._config(tmp)
            first = channel(config=cfg)
            first._set_frozen(True, "honeytoken")
            first._self_quarantine_event = "self:9"
            first._quarantine_released["self:9"] = time.time()
            first._quarantine_cards["self:9"] = {
                "code_hash": first._code_hash("123456"), "alias": "hermes",
                "at": time.time(), "message_id": 90, "used": time.time()}
            first._save_quarantine()
            second = channel(config=cfg)           # crash after the save, before unfreezing
            run(second._restore_freeze_state())
            self.assertFalse(second._frozen)
            self.assertIsNone(second._freeze_ref)


class TestTwoPostersWithDifferentViews(unittest.TestCase):
    def test_the_earlier_card_wins_when_the_two_views_disagree(self):
        from tests.test_quarantine import _bot
        hermes = _bot("Hermes", "HermesBot",
                      {"Codex": "CodexBot", "Antigravity": "AntigravityBot"})
        antigravity = _bot("Antigravity", "AntigravityBot",
                           {"Hermes": "HermesBot", "Codex": "CodexBot"})
        for ch in (hermes, antigravity):
            ch._local_quarantine["codex"] = {
                "seen_by": "Hermes", "event": EVENT, "message_id": 1,
                "since": time.time() - 60}
        # Hermes also holds a DM-only record for Antigravity, so its clean set is {hermes};
        # Antigravity, which never saw it, elects itself. Both post a card.
        hermes._local_quarantine["antigravity"] = {
            "seen_by": "Hermes", "event": "dm:1", "message_id": 3,
            "since": time.time() - 60}
        self.assertEqual(hermes._elected_releaser(EVENT), "hermes")
        self.assertEqual(antigravity._elected_releaser(EVENT), "antigravity")
        hermes._quarantine_cards[EVENT] = {
            "code_hash": hermes._code_hash("111111"), "alias": "hermes",
            "at": time.time(), "message_id": 200}
        antigravity._quarantine_cards[EVENT] = {
            "code_hash": antigravity._code_hash("222222"), "alias": "antigravity",
            "at": time.time(), "message_id": 100}
        hermes._record_release_card(
            event(f"RELEASE event={EVENT} code=222222", author_id=PEER_ID,
                  username="Antigravity", is_bot=True, chat_id=GROUP, message_id=100,
                  raw=NS(chat=NS(type="group"))), "antigravity")
        antigravity._record_release_card(
            event(f"RELEASE event={EVENT} code=111111", author_id=PEER_ID,
                  username="Hermes", is_bot=True, chat_id=GROUP, message_id=200,
                  raw=NS(chat=NS(type="group"))), "hermes")
        for ch in (hermes, antigravity):
            self.assertEqual(ch._quarantine_cards[EVENT]["code_hash"],
                             ch._code_hash("222222"))


class TestSignedReleases(unittest.TestCase):
    """#676: admin-signed, event-scoped release records verified by every quarantine fold."""

    def signed_channel(self, public_key, private_key=None):
        cfg = make_config(security={"admin_public_key": public_key,
                                    "admin_signing_key_env": "TEST_ADMIN_RELEASE_KEY"})
        ch = channel(config=cfg)
        if private_key is not None:
            self._env = mock.patch.dict(
                os.environ, {"TEST_ADMIN_RELEASE_KEY": private_key})
            self._env.start()
            self.addCleanup(self._env.stop)
        return ch

    def release_approval_card(self, ch, aliases=("codex",)):
        from swarmly.telegram import approval_card as ac
        request = ac.release_request(EVENT, aliases, asked_by="hermes", at=1.0)
        ch._approval_cards[request.key] = ac.Card(
            request=request, chat_id=GROUP, message_id=1)
        return request

    def test_an_admin_release_with_a_signing_key_publishes_a_release_record(self):
        from swarmly.crypto import KeyPair
        pair = KeyPair.generate_ed25519("admin")
        ch = self.signed_channel(pair.public_key, pair.private_key)
        quarantined(ch, "codex")
        card(ch)
        reply = command(ch)
        self.assertIn("released codex", reply)
        releases = getattr(ch.state_link, "quarantine_releases", {})
        self.assertTrue(releases)
        record = releases.get(EVENT, {})
        self.assertEqual(record.get("event"), EVENT)
        self.assertEqual(record.get("aliases"), ["codex"])
        self.assertTrue(str(record.get("signature") or "").startswith("ed25519:"))

    def test_a_legitimate_admin_release_mints_the_record_and_a_peer_adopts_it(self):
        from swarmly.telegram import admin_release
        private, public = admin_release.generate_keypair()
        ch = self.signed_channel(public, private)
        quarantined(ch, "codex")
        card(ch)
        reply = command(ch)
        self.assertIn("released codex", reply)
        record = ch.state_link.quarantine_releases[EVENT]
        self.assertTrue(admin_release.verify_release(record, EVENT, public, alias="codex"))
        self.assertEqual(record["aliases"], ["codex"])
        # An offline peer that reads the signed record from the store adopts the release
        # without ever seeing the admin's Telegram command.
        peer = self.signed_channel(public)
        peer._local_quarantine["codex"] = dict(ch._local_quarantine.get("codex") or {
            "seen_by": "Hermes", "event": EVENT, "message_id": 1, "since": 1.0})
        peer.state_link.quarantine_releases[EVENT] = record
        # The signed record alone already filters the alias from the view (no local mark).
        self.assertNotIn("codex", peer._quarantine_view())
        self.assertNotIn(EVENT, peer._quarantine_released)
        peer._enforce_self_quarantine()
        self.assertNotIn("codex", peer._quarantine_view())
        self.assertNotIn("codex", peer._local_quarantine)
        self.assertIn(EVENT, peer._quarantine_released)

    def test_a_forged_release_is_ignored_even_from_a_lease_holder(self):
        from swarmly.telegram import admin_release
        private, public = admin_release.generate_keypair()
        other_private, _other_public = admin_release.generate_keypair()
        ch = self.signed_channel(public)
        ch.is_coordinator = lambda **kwargs: True
        quarantined(ch, "codex")
        ch._sticky_quarantine["codex"] = dict(ch._local_quarantine["codex"])
        unsigned = {"kind": admin_release.KIND, "schema": admin_release.SCHEMA,
                    "event": EVENT, "aliases": ["codex"], "at": 1000.0}
        wrong_key = admin_release.sign_release(EVENT, ["codex"], other_private, at=1000.0)
        for record in (unsigned, wrong_key, dict(unsigned, signature="ed25519:AAAA")):
            ch.state_link.quarantine_releases[EVENT] = record
            self.assertIn("codex", ch._quarantine_view())
            self.assertFalse(ch._signed_release_covers(EVENT, "codex"))
            # Adoption runs in _enforce_self_quarantine; it must not trust the record.
            ch._enforce_self_quarantine()
            self.assertIn("codex", ch._quarantine_view())
            self.assertIn("codex", ch._local_quarantine)
            self.assertIn("codex", ch._sticky_quarantine)
            self.assertNotIn(EVENT, ch._quarantine_released)

    def test_a_signed_release_adopts_only_its_signed_aliases(self):
        from swarmly.telegram import admin_release
        private, public = admin_release.generate_keypair()
        ch = self.signed_channel(public)
        ch._local_quarantine["codex"] = {
            "seen_by": "Hermes", "event": EVENT, "message_id": 1, "since": 1.0}
        ch._local_quarantine["deepseek"] = {
            "seen_by": "Hermes", "event": EVENT, "message_id": 1, "since": 1.0}
        ch._sticky_quarantine["codex"] = dict(ch._local_quarantine["codex"])
        ch._sticky_quarantine["deepseek"] = dict(ch._local_quarantine["deepseek"])
        ch.state_link.quarantine_releases[EVENT] = admin_release.sign_release(
            EVENT, ["codex"], private, at=1000.0)
        self.assertEqual(sorted(ch._quarantine_view()), ["deepseek"])
        self.assertFalse(ch._signed_release_covers(EVENT, "deepseek"))
        ch._enforce_self_quarantine()
        self.assertEqual(sorted(ch._quarantine_view()), ["deepseek"])
        self.assertNotIn("codex", ch._local_quarantine)
        self.assertNotIn("codex", ch._sticky_quarantine)
        self.assertIn("deepseek", ch._local_quarantine)
        self.assertIn("deepseek", ch._sticky_quarantine)
        self.assertNotIn(EVENT, ch._quarantine_released)

    def test_a_marked_released_honeytoken_trip_unfreezes(self):
        ch = channel()
        ch._set_frozen(True, "honeytoken")
        ch._self_quarantine_event = EVENT
        ch._quarantine_released[EVENT] = time.time()
        ch._enforce_self_quarantine()
        self.assertFalse(ch._frozen)
        self.assertIsNone(ch._freeze_ref)

    def test_restart_recognizes_a_signed_release_without_a_local_mark(self):
        from swarmly.telegram import admin_release
        with tempfile.TemporaryDirectory() as tmp:
            private, public = admin_release.generate_keypair()
            cfg = make_config(state={"dir": tmp},
                              security={"admin_public_key": public,
                                        "admin_signing_key_env": "TEST_ADMIN_RELEASE_KEY"})
            cfg.source_path = Path(tmp) / "config.yaml"
            first = channel(config=cfg)
            first._set_frozen(True, "honeytoken")
            first._self_quarantine_event = EVENT
            first._save_quarantine()
            me = first.config.identity.alias.lower()
            second = channel(config=cfg)
            second.state_link.quarantine_releases[EVENT] = admin_release.sign_release(
                EVENT, [me], private, at=time.time())
            run(second._restore_freeze_state())
            self.assertFalse(second._frozen)
            self.assertIsNone(second._freeze_ref)

    def test_an_unusable_signing_key_refuses_and_keeps_quarantine(self):
        from swarmly.crypto import KeyPair
        pair = KeyPair.generate_ed25519("admin")
        ch = self.signed_channel(pair.public_key, "not-a-valid-private-key")
        quarantined(ch, "codex")
        card(ch)
        reply = command(ch)
        self.assertIn("quarantine remains in force", reply)
        self.assertIn("codex", ch._quarantine_view())
        self.assertNotIn(EVENT, ch.state_link.quarantine_releases)

    def test_typed_unquarantine_allows_local_fallback_only_when_env_unset(self):
        from swarmly.crypto import KeyPair
        pair = KeyPair.generate_ed25519("admin")
        ch = self.signed_channel(pair.public_key, "")
        quarantined(ch, "codex")
        card(ch)
        reply = command(ch)
        self.assertIn("released codex", reply)
        self.assertNotIn("codex", ch._quarantine_view())
        self.assertNotIn(EVENT, ch.state_link.quarantine_releases)

    def test_a_signed_record_replayed_for_another_event_is_ignored(self):
        from swarmly.telegram import admin_release
        private, public = admin_release.generate_keypair()
        ch = self.signed_channel(public)
        ch._local_quarantine["codex"] = {
            "seen_by": "Hermes", "event": "g:2", "message_id": 2, "since": 1.0}
        record_for_other_event = admin_release.sign_release(EVENT, ["codex"], private,
                                                            at=1000.0)
        ch.state_link.quarantine_releases["g:2"] = record_for_other_event
        self.assertIn("codex", ch._quarantine_view())
        self.assertFalse(ch._signed_release_covers("g:2", "codex"))
        # the signature binds the event and the aliases: editing either fails verification
        tampered = dict(admin_release.sign_release("g:2", ["codex", "hermes"], private,
                                                   at=1000.0), aliases=["codex"])
        ch.state_link.quarantine_releases["g:2"] = tampered
        self.assertIn("codex", ch._quarantine_view())


    def test_typed_approve_release_without_code_uses_the_live_card(self):
        from swarmly.telegram import admin_release
        private, public = admin_release.generate_keypair()
        ch = self.signed_channel(public, private)
        quarantined(ch, "codex")
        card(ch)
        reply = run(ch.handle_event(admin(f"/approve@HermesBot release {EVENT}")))
        self.assertIn("released codex", reply)
        record = ch.state_link.quarantine_releases[EVENT]
        self.assertTrue(admin_release.verify_release(record, EVENT, public, alias="codex"))
        self.assertNotIn("codex", ch._quarantine_view())

    def test_typed_approve_release_takes_the_same_signing_path(self):
        from swarmly.telegram import admin_release
        private, public = admin_release.generate_keypair()
        ch = self.signed_channel(public, private)
        quarantined(ch, "codex")
        card(ch)
        reply = run(ch.handle_event(admin(f"/approve@HermesBot release {EVENT} 123456")))
        self.assertIn("released codex", reply)
        self.assertNotIn("codex", ch._quarantine_view())
        record = ch.state_link.quarantine_releases[EVENT]
        self.assertTrue(admin_release.verify_release(record, EVENT, public, alias="codex"))
        # a valid code for one event cannot be replayed as a release of another event
        other = self.signed_channel(public, private)
        quarantined(other, "codex")
        card(other)
        reply = run(other.handle_event(admin(f"/approve@HermesBot release g:2 123456")))
        self.assertIn("not valid for that event", reply)
        self.assertIn("codex", other._quarantine_view())
        self.assertNotIn("g:2", other.state_link.quarantine_releases)

    def test_the_release_card_approve_button_mints_the_signed_record(self):
        from swarmly.telegram import admin_release
        from swarmly.telegram import approval_card as ac
        from swarmly.telegram import control_press as cp
        from tests.test_control_center import FakeBot
        from tests.test_quarantine import _bot
        from tests.test_telegram_channel import ADMIN_ID
        private, public = admin_release.generate_keypair()
        with mock.patch.dict(os.environ, {"TEST_ADMIN_RELEASE_KEY": private}):
            ch = _bot("Antigravity", "AntigravityBot",
                      {"Hermes": "HermesBot", "Codex": "CodexBot"})
            ch.config.security.admin_public_key = public
            ch.config.security.admin_signing_key_env = "TEST_ADMIN_RELEASE_KEY"
            ch.bot = FakeBot(shared_pin=True)
            quarantined(ch, "codex")
            run(ch._maybe_post_release_card(now=time.time()))
            self.assertEqual(len(ch.bot.sent), 1)
            sent = ch.bot.sent[-1]
            self.assertIn("RELEASE event=", sent["text"])
            markup = sent.get("reply_markup")
            self.assertIsNotNone(markup, "release card carries an Approve button")
            rows = markup["inline_keyboard"] if isinstance(markup, dict) \
                else markup.inline_keyboard
            callback = None
            for row in rows:
                for button in row:
                    text = button["text"] if isinstance(button, dict) \
                        else getattr(button, "text", "")
                    data = button.get("callback_data") if isinstance(button, dict) \
                        else getattr(button, "callback_data", None)
                    if "Approve" in str(text):
                        callback = data
            self.assertTrue(callback)
            asked = {}
            first = run(ch.handle_control_press(
                cp.Press(user_id=ADMIN_ID, data=callback, at=1000.0),
                observed=asked))
            self.assertEqual(asked.get("verdict"), cp.RUN, first)
            self.assertIn("Takes effect in 15 seconds", first)
            self.assertNotIn(EVENT, getattr(ch.state_link, "quarantine_releases", {}))
            window = ch._test_clock["t"] + ac.UNDO_SECONDS + 1.0
            run(ch._approvals_tick(now=window))
            record = ch.state_link.quarantine_releases[EVENT]
            self.assertTrue(admin_release.verify_release(record, EVENT, public,
                                                         alias="codex"))
            self.assertNotIn("codex", ch._quarantine_view())

    def test_no_admin_public_key_warns_and_returns_failed(self):
        from swarmly.telegram import admin_release
        private, _public = admin_release.generate_keypair()
        cfg = make_config(security={"admin_signing_key_env": "TEST_ADMIN_RELEASE_KEY"})
        ch = channel(config=cfg)
        with mock.patch.dict(os.environ, {"TEST_ADMIN_RELEASE_KEY": private}):
            with self.assertLogs("swarmly.telegram", level="WARNING") as logs:
                result = run(ch._publish_signed_release(EVENT, ["codex"]))
        self.assertEqual(result, "failed")
        self.assertTrue(any("admin_public_key" in line and "local only" in line
                            for line in logs.output), logs.output)
        self.assertEqual(getattr(ch.state_link, "quarantine_releases", {}), {})

    def test_typed_approve_release_refuses_when_signing_unavailable(self):
        from swarmly.crypto import KeyPair
        pair = KeyPair.generate_ed25519("admin")
        for key in ("not-a-valid-private-key", ""):
            with self.subTest(key=key):
                ch = self.signed_channel(pair.public_key, key)
                quarantined(ch, "codex")
                card(ch)
                reply = run(ch.handle_event(admin(f"/approve@HermesBot release {EVENT}")))
                self.assertIn("/unquarantine@", reply)
                self.assertIn("codex", ch._quarantine_view())
                self.assertNotIn(EVENT, ch.state_link.quarantine_releases)

    def test_typed_approve_release_refuses_an_expired_release_card(self):
        from swarmly.telegram import admin_release
        private, public = admin_release.generate_keypair()
        ch = self.signed_channel(public, private)
        quarantined(ch, "codex")
        card(ch, age=ch.RELEASE_CODE_TTL + 5)
        reply = run(ch.handle_event(admin(f"/approve@HermesBot release {EVENT}")))
        self.assertIn("not live", reply)
        self.assertIn("codex", ch._quarantine_view())
        self.assertNotIn(EVENT, ch.state_link.quarantine_releases)

    def test_typed_approve_release_refuses_an_already_used_release_card(self):
        from swarmly.telegram import admin_release
        private, public = admin_release.generate_keypair()
        ch = self.signed_channel(public, private)
        quarantined(ch, "codex")
        card(ch)
        ch._quarantine_cards[EVENT]["used"] = time.time() - 1
        reply = run(ch.handle_event(admin(f"/approve@HermesBot release {EVENT}")))
        self.assertIn("not live", reply)
        self.assertIn("codex", ch._quarantine_view())
        self.assertNotIn(EVENT, ch.state_link.quarantine_releases)

    def test_a_second_press_on_an_approved_release_card_is_refused(self):
        from swarmly.telegram import admin_release
        from swarmly.telegram import approval_card as ac
        from swarmly.telegram import control_press as cp
        private, public = admin_release.generate_keypair()
        ch = self.signed_channel(public, private)
        quarantined(ch, "codex")
        card(ch)
        request = self.release_approval_card(ch)
        approve_press = cp.Press(user_id=ADMIN_ID, data=ac.callback_data(request),
                                 at=1000.0)
        asked = {}
        run(ch.handle_control_press(approve_press, observed=asked))
        self.assertEqual(asked.get("verdict"), cp.RUN)
        window = ch._test_clock["t"] + ac.UNDO_SECONDS + 1.0
        run(ch._approvals_tick(now=window))
        self.assertIn(EVENT, ch.state_link.quarantine_releases)
        record = dict(ch.state_link.quarantine_releases[EVENT])
        self.assertNotIn("codex", ch._quarantine_view())
        again = {}
        refused = run(ch.handle_control_press(approve_press, observed=again))
        self.assertEqual(again.get("verdict"), cp.REFUSED, refused)
        self.assertIn("already approved", refused)
        self.assertEqual(ch.state_link.quarantine_releases[EVENT], record)

    def test_a_card_press_on_a_used_release_card_is_refused(self):
        from swarmly.telegram import admin_release
        from swarmly.telegram import approval_card as ac
        from swarmly.telegram import control_press as cp
        private, public = admin_release.generate_keypair()
        ch = self.signed_channel(public, private)
        quarantined(ch, "codex")
        card(ch)
        ch._quarantine_cards[EVENT]["used"] = time.time() - 1
        request = self.release_approval_card(ch)
        approve_press = cp.Press(user_id=ADMIN_ID, data=ac.callback_data(request),
                                 at=time.time())
        asked = {}
        refused = run(ch.handle_control_press(approve_press, observed=asked))
        self.assertEqual(asked.get("verdict"), cp.REFUSED, refused)
        self.assertIn("no longer valid", refused)
        self.assertIn("codex", ch._quarantine_view())
        self.assertNotIn(EVENT, ch.state_link.quarantine_releases)
        self.assertNotIn("approved_at", ch._approval_cards[request.key].extra)
        self.assertNotIn("approve_pending", ch._approval_cards[request.key].extra)

    def test_option_b_omits_approve_button_and_refuses_armed_confirm_when_unsigned(self):
        from swarmly.telegram import approval_card as ac
        from swarmly.telegram import control_press as cp
        from tests.test_control_center import FakeBot
        from tests.test_quarantine import _bot
        from tests.test_telegram_channel import ADMIN_ID
        ch = _bot("Antigravity", "AntigravityBot",
                  {"Hermes": "HermesBot", "Codex": "CodexBot"})
        ch.bot = FakeBot(shared_pin=True)
        quarantined(ch, "codex")
        run(ch._maybe_post_release_card(now=time.time()))
        self.assertEqual(len(ch.bot.sent), 1)
        markup = ch.bot.sent[-1].get("reply_markup")
        rows = markup["inline_keyboard"] if isinstance(markup, dict) else markup.inline_keyboard
        labels = [b["text"] if isinstance(b, dict) else b.text for row in rows for b in row]
        self.assertNotIn(ac.APPROVE_LABEL, labels)
        self.assertIn(ac.DISMISS_LABEL, labels)

        req = self.release_approval_card(ch)
        ch._approval_cards[req.key].extra["confirm_armed"] = True
        ch.control_policy().remember(ac.confirm_code(req.key), ac.ACTION, req.key,
                                     actor=str(ADMIN_ID))
        with self.assertLogs("swarmly.telegram", level="INFO") as logs:
            asked = {}
            reply1 = run(ch.handle_control_press(
                cp.Press(user_id=ADMIN_ID, data=ac.callback_data(req), at=time.time()),
                observed=asked))
            done = {}
            reply2 = run(ch.handle_control_press(
                cp.Press(user_id=ADMIN_ID, data=f"ctl:confirm:{ac.confirm_code(req.key)}",
                         at=time.time()), observed=done))
        self.assertEqual(asked.get("verdict"), cp.REFUSED, reply1)
        self.assertEqual(done.get("verdict"), cp.REFUSED, reply2)
        self.assertIn("codex", ch._quarantine_view())
        self.assertIsNone(ch._quarantine_cards[EVENT].get("used"))
        self.assertTrue(any("refused" in line.lower() for line in logs.output), logs.output)

    def test_sign_before_finish_keeps_quarantine_when_publish_fails(self):
        from swarmly.telegram import admin_release
        from swarmly.telegram import approval_card as ac
        from swarmly.telegram import control_press as cp
        from tests.test_telegram_channel import ADMIN_ID
        private, public = admin_release.generate_keypair()
        ch = self.signed_channel(public, private)
        from tests.test_control_center import FakeBot
        ch.bot = FakeBot(shared_pin=True)
        quarantined(ch, "codex")
        card(ch)
        req = self.release_approval_card(ch)
        async def fail_write(_event, _record):
            return False
        ch.state_link.write_quarantine_release = fail_write
        asked = {}
        first = run(ch.handle_control_press(
            cp.Press(user_id=ADMIN_ID, data=ac.callback_data(req), at=1000.0),
            observed=asked))
        self.assertEqual(asked.get("verdict"), cp.RUN, first)
        self.assertIn("Takes effect in 15 seconds", first)
        window = ch._test_clock["t"] + ac.UNDO_SECONDS + 1.0
        run(ch._approvals_tick(now=window))
        self.assertIn("codex", ch._quarantine_view())
        self.assertIsNone(ch._quarantine_cards[EVENT].get("used"))
        self.assertNotIn(EVENT, getattr(ch.state_link, "quarantine_releases", {}))
        # The failure leaves the card open again, not stuck pending or approved.
        self.assertNotIn("approve_pending", ch._approval_cards[req.key].extra)
        self.assertNotIn("approved_at", ch._approval_cards[req.key].extra)
        self.assertIn("did not take effect", ch.bot.edits[-1]["text"])

    def test_typed_unquarantine_rate_limits_and_locks_after_misses(self):
        ch = channel()
        quarantined(ch, "codex")
        card(ch)
        clock = [1000.0]
        ch._clock = lambda: clock[0]
        # Rapid second attempt is rate-limited
        r1 = command(ch, code="000001")
        self.assertIn("not valid", r1)
        r_fast = command(ch, code="000002")
        self.assertIn("too many", r_fast.lower())
        # Advance clock past rate limit for remaining misses until lock
        for i in range(2, ch.RELEASE_CODE_MAX_ATTEMPTS + 1):
            clock[0] += 5.0
            command(ch, code=f"00000{i}")
        clock[0] += 5.0
        locked_reply = command(ch, code="123456")
        self.assertIn("locked", locked_reply.lower())
        self.assertIn("codex", ch._quarantine_view())

    def test_signer_only_election_and_shared_can_sign_release_flag(self):
        from swarmly.telegram import admin_release
        from swarmly.telegram import snapshot as snapshot_mod
        from swarmly.telegram.presence import Pulse
        from tests.test_quarantine import _bot
        private, public = admin_release.generate_keypair()
        with mock.patch.dict(os.environ, {"TEST_ADMIN_RELEASE_KEY": private}):
            ch_signer = _bot("Hermes", "HermesBot",
                             {"Antigravity": "AntigravityBot", "Codex": "CodexBot"})
            ch_signer.config.security.admin_public_key = public
            ch_signer.config.security.admin_signing_key_env = "TEST_ADMIN_RELEASE_KEY"
            ch_signer.state_link = type("FakeLink", (), {
                "write_quarantine_release": staticmethod(lambda *a, **kw: True)
            })()
            snap_signer = snapshot_mod.Snapshot.from_dict(ch_signer.status_snapshot().to_dict())
            self.assertTrue(snap_signer.can_sign_release)

        ch_nosig = _bot("Antigravity", "AntigravityBot",
                        {"Hermes": "HermesBot", "Codex": "CodexBot"})
        snap_nosig = snapshot_mod.Snapshot.from_dict(ch_nosig.status_snapshot().to_dict())
        self.assertFalse(snap_nosig.can_sign_release)
        now = time.time()
        ch_nosig.presence().note(Pulse(
            alias="Hermes", at=now, status=snap_signer.to_dict()))
        ch_nosig.presence().note(Pulse(
            alias="Antigravity", at=now, status=snap_nosig.to_dict()))
        ch_nosig._local_quarantine["codex"] = {"event": EVENT, "since": 1.0}
        self.assertEqual(ch_nosig._elected_releaser(EVENT), "hermes")

    def test_one_bot_quarantined_swarm_posts_code_refuses_button_and_allows_typed_unquarantine(self):
        from swarmly.telegram import admin_release
        from swarmly.telegram import approval_card as ac
        from swarmly.telegram import control_press as cp
        from tests.test_control_center import FakeBot
        from tests.test_quarantine import _bot
        from tests.test_telegram_channel import ADMIN_ID
        private, public = admin_release.generate_keypair()
        with mock.patch.dict(os.environ, {"TEST_ADMIN_RELEASE_KEY": private}):
            ch = _bot("Hermes", "HermesBot", {})
            ch.config.peers = {}
            ch.config.security.admin_public_key = public
            ch.config.security.admin_signing_key_env = "TEST_ADMIN_RELEASE_KEY"
            ch.bot = FakeBot(shared_pin=True)
            ch._frozen = True
            ch._freeze_ref = "honeytoken"
            ch._self_quarantine_event = EVENT
            ch._local_quarantine["hermes"] = {"event": EVENT, "since": 1.0}
            self.assertEqual(ch._elected_releaser(EVENT), "hermes")
            run(ch._maybe_post_release_card(now=time.time()))
            self.assertEqual(len(ch.bot.sent), 1)
            m = ch._RELEASE_CARD.match(ch.bot.sent[0]["text"])
            self.assertIsNotNone(m)
            code = m.group("code")
            req = self.release_approval_card(ch)
            asked = {}
            refused = run(ch.handle_control_press(
                cp.Press(user_id=ADMIN_ID, data=ac.callback_data(req), at=time.time()),
                observed=asked))
            self.assertEqual(asked.get("verdict"), cp.REFUSED, refused)
            reply = run(ch.handle_event(admin(f"/unquarantine@HermesBot {code}")))
            self.assertIn("released hermes", reply)
            self.assertFalse(ch._frozen)

    def test_typed_approve_release_rate_limits_and_locks_after_misses(self):
        from swarmly.telegram import admin_release
        private, public = admin_release.generate_keypair()
        ch = self.signed_channel(public, private)
        quarantined(ch, "codex")
        card(ch)
        clock = [1000.0]
        ch._clock = lambda: clock[0]
        r1 = run(ch.handle_event(admin(f"/approve@HermesBot release {EVENT} 000001")))
        self.assertIn("not valid", r1)
        r_fast = run(ch.handle_event(admin(f"/approve@HermesBot release {EVENT} 000002")))
        self.assertIn("too many", r_fast.lower())
        for i in range(2, ch.RELEASE_CODE_MAX_ATTEMPTS + 1):
            clock[0] += 5.0
            run(ch.handle_event(admin(f"/approve@HermesBot release {EVENT} 00000{i}")))
        clock[0] += 5.0
        locked = run(ch.handle_event(admin(f"/approve@HermesBot release {EVENT} 123456")))
        self.assertIn("locked", locked.lower())
        self.assertIn("codex", ch._quarantine_view())

    @staticmethod
    def _html_validating_bot():
        from html.parser import HTMLParser
        from tests.test_control_center import FakeBot

        class _StrictHtmlChecker(HTMLParser):
            def __init__(self):
                super().__init__(convert_charrefs=False)
                self.stack = []

            def handle_starttag(self, tag, attrs):
                self.stack.append(tag)

            def handle_endtag(self, tag):
                if not self.stack or self.stack[-1] != tag:
                    raise ValueError(f"Unmatched end tag </{tag}>")
                self.stack.pop()

            def check(self, text):
                self.stack.clear()
                self.feed(text)
                self.close()
                if self.stack:
                    raise ValueError(
                        f'Can\'t find end tag corresponding to start tag "{self.stack[-1]}"')

        class _HtmlValidatingBot(FakeBot):
            def __init__(self):
                super().__init__(shared_pin=True)
                self.deleted = []

            async def send_message(self, **kwargs):
                if kwargs.get("parse_mode", "HTML") == "HTML":
                    _StrictHtmlChecker().check(kwargs.get("text") or "")
                return await super().send_message(**kwargs)

            async def edit_message_text(self, **kwargs):
                if kwargs.get("parse_mode", "HTML") == "HTML":
                    _StrictHtmlChecker().check(kwargs.get("text") or "")
                return await super().edit_message_text(**kwargs)

            async def delete_message(self, **kwargs):
                self.deleted.append((kwargs.get("chat_id"), kwargs.get("message_id")))
                return True

        return _HtmlValidatingBot()

    def test_unsigned_release_card_survives_html_default_parse_mode_and_peer_parses(self):
        from swarmly.telegram import approval_card as ac
        from tests.test_quarantine import _bot

        ch = _bot("Antigravity", "Antigravity<Bot>&1", {"Codex": "CodexBot"})
        ch.bot = self._html_validating_bot()
        ch.send = mock.AsyncMock(return_value=True)
        ch._local_quarantine["codex"] = {
            "event": EVENT, "since": 1.0, "reason": "honeytoken <alert> & check"}
        run(ch._maybe_post_release_card(now=time.time()))
        self.assertEqual(len(ch.bot.sent), 1)
        ch.send.assert_not_awaited()
        sent = ch.bot.sent[0]
        markup = sent.get("reply_markup")
        rows = markup["inline_keyboard"] if isinstance(markup, dict) else markup.inline_keyboard
        labels = [b["text"] if isinstance(b, dict) else b.text for row in rows for b in row]
        self.assertIn(ac.DISMISS_LABEL, labels)
        self.assertNotIn(ac.APPROVE_LABEL, labels)

        peer = _bot("Codex", "CodexBot", {"Antigravity": "AntigravityBot"})
        peer._local_quarantine["codex"] = {"event": EVENT, "since": 1.0}
        self.assertTrue(peer._record_release_card(
            event(f"[Antigravity] {sent['text']}", author_id=PEER_ID,
                  username="AntigravityBot", is_bot=True, chat_id=GROUP,
                  message_id=ch.bot.next_id, raw=NS(chat=NS(type="group"))),
            "antigravity"))
        self.assertIn(EVENT, peer._quarantine_cards)

    def test_approval_card_and_control_post_survive_html_default_parse_mode(self):
        from swarmly.telegram import approval_card as ac
        from tests.test_quarantine import _bot

        ch = _bot("Antigravity", "AntigravityBot", {"Codex": "CodexBot"})
        ch.bot = self._html_validating_bot()
        req = ac.Request(
            repo="eeftychiou/swarmly", head="abcdef1234567890",
            branch="feat/<tag>&1", files=["docs/<bad>.md"],
            asked_by="codex<1>", title="Fix <broken> & tag")
        c = ac.Card(request=req, chat_id=-1001234567890, thread_id=42, posted_at=100.0)
        run(ch._send_approval_card(c))
        self.assertIsNotNone(c.message_id)
        self.assertTrue(run(ch._edit_approval_card(c, ac.render(req), ac.keyboard(req))))

        sent_picker = run(ch.bot.send_message(**ch._control_post(
            -1001234567890, 42, text="Model for <target>&bot: pick one below.")))
        self.assertIsNotNone(sent_picker.message_id)

    def test_replacing_own_expired_release_card_retires_pre_inbox_card(self):
        from swarmly.telegram import approval_card as ac
        from tests.test_control_center import FakeBot
        from tests.test_quarantine import _bot

        class _RetiringBot(FakeBot):
            def __init__(self):
                super().__init__(shared_pin=True)
                self.deleted = []
                self.cleared_markup = []

            async def edit_message_reply_markup(self, **kwargs):
                self.cleared_markup.append((kwargs.get("chat_id"), kwargs.get("message_id")))
                return True

            async def delete_message(self, **kwargs):
                self.deleted.append((kwargs.get("chat_id"), kwargs.get("message_id")))
                return True

        ch = _bot("Antigravity", "AntigravityBot", {"Codex": "CodexBot"})
        ch.bot = _RetiringBot()
        ch._local_quarantine["codex"] = {"event": EVENT, "since": 1.0}
        t0 = 10_000.0
        run(ch._maybe_post_release_card(now=t0))
        self.assertEqual(len(ch.bot.sent), 1)
        first_mid = ch._quarantine_cards[EVENT]["message_id"]

        # Bind Admin inbox after the first card was posted outside it.
        ch._admin_inbox_topic = lambda: 777
        t1 = t0 + ch.RELEASE_CODE_TTL + 10.0
        run(ch._maybe_post_release_card(now=t1))
        self.assertEqual(len(ch.bot.sent), 2)
        second_mid = ch._quarantine_cards[EVENT]["message_id"]
        self.assertIn((ch.config.identity.home_channel_id, first_mid), ch.bot.deleted)
        req = ac.release_request(EVENT, ["codex"])
        self.assertEqual(ch._approval_cards[req.key].message_id, second_mid)
        self.assertEqual(ch._approval_cards[req.key].thread_id, 777)

        # Failed delete/edit on retire must not block posting the next replacement.
        ch.bot.delete_message = mock.AsyncMock(side_effect=RuntimeError("boom"))
        ch.bot.edit_message_text = mock.AsyncMock(side_effect=RuntimeError("boom"))
        t2 = t1 + ch.RELEASE_CODE_TTL + 10.0
        run(ch._maybe_post_release_card(now=t2))
        self.assertEqual(len(ch.bot.sent), 3)

    def test_expired_unquarantine_refusal_points_to_live_card_without_code(self):
        from tests.test_control_center import FakeBot
        from tests.test_quarantine import _bot
        ch = _bot("Antigravity", "AntigravityBot", {"Codex": "CodexBot"})
        ch.bot = FakeBot(shared_pin=True)
        ch._admin_inbox_topic = lambda: 777
        ch._local_quarantine["codex"] = {"event": EVENT, "since": 1.0}
        run(ch._maybe_post_release_card(now=time.time()))
        live_code = ch._RELEASE_CARD.match(ch.bot.sent[-1]["text"]).group("code")
        live_mid = ch._quarantine_cards[EVENT]["message_id"]

        bad_code = "000000" if live_code != "000000" else "111111"
        reply = run(ch.handle_event(admin(f"/unquarantine@AntigravityBot {bad_code}")))
        self.assertIn("Admin inbox", reply)
        self.assertIn(f"/777/{live_mid}", reply)
        self.assertNotIn(live_code, reply)
        self.assertNotIn(bad_code, reply)
