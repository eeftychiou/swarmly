"""The authority table and principal resolution (dashboard v2 §4.2, issue #558)."""

from __future__ import annotations

import unittest
from types import SimpleNamespace as NS

from swarmly.telegram import authority
from swarmly.telegram.config import AgentConfig
from swarmly.telegram.control import CONTROLS
from swarmly.telegram.authority import (
    ACTION_TIERS,
    Principal,
    PrincipalKind,
    Tier,
    admin_ingress,
    gitbus_principal,
    may_command,
    telegram_principal,
    tier_of,
)

ADMIN_ID = 1234567890
DESK_ID = 4242
PEER_ID = 5555
GROUP = -1001234567890


def config(**overrides):
    data = {
        "agent": {"name": "HermesBot", "alias": "Hermes", "bot_token": "123456:TEST",
                  "home_channel_id": GROUP, "admin_user_id": ADMIN_ID},
        "peers": {"Codex": "CodexBot", "Claudebot": "ClaudebotBot"},
    }
    data.update(overrides)
    return AgentConfig.from_dict(data)


class TestTheActionTable(unittest.TestCase):
    def test_every_wireable_control_has_a_tier(self):
        missing = sorted({row.action for row in CONTROLS} - set(ACTION_TIERS))
        self.assertEqual(missing, [])

    def test_every_tier_has_an_action(self):
        self.assertEqual({int(tier) for tier in ACTION_TIERS.values()}, {0, 1, 2, 3})
        self.assertEqual(tier_of("bot.unquarantine"), Tier.RELEASE)

    def test_an_unknown_action_has_no_tier_and_no_grant(self):
        self.assertIsNone(tier_of("bot.not_a_control"))
        self.assertFalse(may_command(Principal(PrincipalKind.ADMIN), "bot.not_a_control"))


class TestMayCommand(unittest.TestCase):
    ACTIONS = {
        Tier.STOP: "bot.pause",
        Tier.TUNE: "bot.model",
        Tier.RESTART: "bot.resume",
        Tier.RELEASE: "bot.unquarantine",
    }
    EXPECTED = {
        PrincipalKind.ADMIN: (True, True, True, True),
        PrincipalKind.DESK: (True, True, True, False),
        PrincipalKind.COORDINATOR: (True, False, False, False),  # stops only; the desk relays
        PrincipalKind.PEER: (True, False, False, False),
        PrincipalKind.QUARANTINED: (False, False, False, False),
        PrincipalKind.UNKNOWN: (False, False, False, False),
    }

    def test_every_tier_by_every_principal(self):
        for kind, expected in self.EXPECTED.items():
            principal = Principal(kind, carrier="telegram")
            for (tier, action), want in zip(self.ACTIONS.items(), expected):
                with self.subTest(kind=kind, tier=tier):
                    self.assertIs(may_command(principal, action), want)

    def test_a_synthetic_author_id_never_grants(self):
        for kind in (PrincipalKind.ADMIN, PrincipalKind.DESK, PrincipalKind.COORDINATOR):
            principal = Principal(kind, carrier="telegram", synthetic=True)
            for action in self.ACTIONS.values():
                with self.subTest(kind=kind, action=action):
                    self.assertFalse(may_command(principal, action))


class TestAdminIngress(unittest.TestCase):
    def test_a_persons_own_message_is_the_admin(self):
        self.assertTrue(admin_ingress(author_id=ADMIN_ID, admin_user_id=ADMIN_ID,
                                      author_is_bot=False))

    def test_a_stranger_is_not(self):
        self.assertFalse(admin_ingress(author_id=PEER_ID, admin_user_id=ADMIN_ID,
                                       author_is_bot=False))

    def test_a_post_as_the_group_or_channel_is_never_the_admin(self):
        raw = NS(sender_chat=NS(id=GROUP))
        self.assertFalse(admin_ingress(author_id=ADMIN_ID, admin_user_id=ADMIN_ID,
                                       author_is_bot=False, raw=raw))

    def test_a_forward_is_never_the_admin(self):
        for raw in (NS(forward_origin=object()), NS(forward_date=1),
                    NS(is_automatic_forward=True)):
            with self.subTest(raw=raw):
                self.assertFalse(admin_ingress(author_id=ADMIN_ID, admin_user_id=ADMIN_ID,
                                               author_is_bot=False, raw=raw))

    def test_a_bot_account_post_is_not_the_admin(self):
        self.assertFalse(admin_ingress(author_id=ADMIN_ID, admin_user_id=ADMIN_ID,
                                       author_is_bot=True, bot_account_post=True))

    def test_via_bot_is_never_the_admin(self):
        raw = NS(via_bot=object())
        self.assertFalse(admin_ingress(author_id=ADMIN_ID, admin_user_id=ADMIN_ID,
                                       author_is_bot=False, raw=raw))


class TestTheTelegramPrincipal(unittest.TestCase):
    def setUp(self):
        self.cfg = config(desk={"user_id": DESK_ID})

    def test_admin_desk_coordinator_peer_and_unknown(self):
        self.assertIs(telegram_principal(author_id=ADMIN_ID, author_username="alice",
                                         config=self.cfg, admin_ingress=True).kind,
                      PrincipalKind.ADMIN)
        self.assertIs(telegram_principal(author_id=DESK_ID, author_username="DeskBot",
                                         config=self.cfg).kind,
                      PrincipalKind.DESK)
        self.assertIs(telegram_principal(author_id=PEER_ID, author_username="Codex",
                                         config=self.cfg).kind,
                      PrincipalKind.PEER)
        self.assertIs(telegram_principal(author_id=PEER_ID, author_username="Claudebot",
                                         config=self.cfg,
                                         coordinator_alias="Claudebot").kind,
                      PrincipalKind.COORDINATOR)
        self.assertIs(telegram_principal(author_id=9999, author_username="stranger",
                                         config=self.cfg).kind,
                      PrincipalKind.UNKNOWN)

    def test_an_admin_id_without_admin_ingress_is_not_the_admin(self):
        principal = telegram_principal(author_id=ADMIN_ID, author_username="alice",
                                       config=self.cfg, admin_ingress=False)
        self.assertIsNot(principal.kind, PrincipalKind.ADMIN)

    def test_a_synthetic_event_is_not_a_person(self):
        principal = telegram_principal(author_id=ADMIN_ID, author_username="alice",
                                       config=self.cfg, admin_ingress=True,
                                       synthetic=True)
        self.assertTrue(principal.synthetic)
        self.assertFalse(may_command(principal, "bot.pause"))

    def test_desk_unset_grants_nothing(self):
        cfg = config()
        self.assertIsNone(cfg.desk.user_id)
        principal = telegram_principal(author_id=DESK_ID, author_username="DeskBot",
                                       config=cfg)
        self.assertIs(principal.kind, PrincipalKind.UNKNOWN)
        self.assertFalse(may_command(principal, "bot.pause"))

    def test_desk_user_id_parses_and_an_unset_one_is_none(self):
        self.assertEqual(config(desk={"user_id": str(DESK_ID)}).desk.user_id, DESK_ID)
        self.assertIsNone(config().desk.user_id)


class TestTheGitbusPrincipal(unittest.TestCase):
    def setUp(self):
        self.cfg = config(desk={"user_id": DESK_ID})

    def test_a_peer_alias_is_a_peer(self):
        self.assertIs(gitbus_principal(sender_alias="Codex", config=self.cfg).kind,
                      PrincipalKind.PEER)

    def test_the_coordinator_alias_is_the_coordinator(self):
        principal = gitbus_principal(sender_alias="Claudebot", config=self.cfg,
                                     coordinator_alias="Claudebot")
        self.assertIs(principal.kind, PrincipalKind.COORDINATOR)
        # 3.2: a coordinator stops work; the desk carries the admin's presses.
        self.assertTrue(may_command(principal, "bot.pause"))
        self.assertFalse(may_command(principal, "bot.resume"))
        self.assertFalse(may_command(principal, "bot.model"))
        self.assertFalse(may_command(principal, "bot.unquarantine"))

    def test_an_unknown_or_desk_alias_is_unknown(self):
        for alias in ("Nobody", "DeskBot"):
            with self.subTest(alias=alias):
                self.assertIs(gitbus_principal(sender_alias=alias, config=self.cfg).kind,
                              PrincipalKind.UNKNOWN)

    def test_a_peer_alias_gets_only_tier_zero(self):
        principal = gitbus_principal(sender_alias="Codex", config=self.cfg)
        self.assertTrue(may_command(principal, "bot.pause"))
        self.assertFalse(may_command(principal, "bot.model"))
        self.assertFalse(may_command(principal, "bot.resume"))

    def test_the_recorded_holder_is_only_tier_zero(self):
        principal = gitbus_principal(sender_alias="Claude", config=self.cfg,
                                     coordinator_alias="", handover=True)
        self.assertIs(principal.kind, PrincipalKind.COORDINATOR)
        self.assertTrue(may_command(principal, "bot.pause"))
        self.assertFalse(may_command(principal, "swarm.lease"))
