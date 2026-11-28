"""The alias gate reads only a message's opening (#479).

A line that starts with ``Alias:`` or ``Alias,`` addresses that bot by name alone (PROTOCOL
Rule 4). On 29 Oct a pasted ``/state`` output whose lines started with a bot's name started a
turn on that bot; the gate now counts the alias only when nothing but framing comes above it,
and never inside quoted code.
"""

import unittest

from swarmly.telegram.channel import alias_address_at
from tests.test_telegram_channel import ADMIN_ID, event, make_channel, run

PEERS = ("Hermes", "Codex", "Antigravity")


class TestAliasAddressAt(unittest.TestCase):

    def assertAddressed(self, text, alias="Codex"):
        self.assertIsNotNone(alias_address_at(text, alias, PEERS), text)

    def assertNotAddressed(self, text, alias="Codex"):
        self.assertIsNone(alias_address_at(text, alias, PEERS), text)

    def test_an_opening_address_counts(self):
        for text in ("Codex, please review", "Codex: first", "  codex , status?",
                     "\n\nCodex: after blank lines"):
            self.assertAddressed(text)

    def test_framing_above_the_address_is_allowed(self):
        self.assertAddressed("[A2A v1.1] NOTE to=Codex id=7\nCodex, status?")
        self.assertAddressed("[Hermes] round 2\n\nCodex: go")
        self.assertAddressed("> Codex: the diff is fine\nCodex, can you confirm?")
        self.assertAddressed("@AntigravityBot @HermesBot:\nCodex: review it")

    def test_every_addressee_line_of_a_handoff_counts(self):
        text = "Antigravity: write the test\nCodex: review it"
        self.assertAddressed(text, "Antigravity")
        self.assertAddressed(text, "Codex")
        self.assertEqual(alias_address_at(text, "Codex", PEERS), text.index("Codex"))

    def test_the_29_oct_paste_addresses_nobody(self):
        self.assertNotAddressed("here is the output\nCodex:\n[Codex] State store: ready")

    def test_an_alias_after_prose_is_content(self):
        self.assertNotAddressed("Round-up of the QA run:\nCodex: pass\nAntigravity: pass")
        self.assertNotAddressed("Hello\nCodex, do X")

    def test_a_handle_with_prose_ends_the_opening(self):
        # The admin asks one bot about a paste: the labels in the paste address nobody.
        self.assertNotAddressed("@HermesBot what does this mean?\nCodex: State store: ready")

    def test_quoted_code_addresses_nobody(self):
        self.assertNotAddressed("```\nCodex: agrees at p4096\n```")
        self.assertNotAddressed("`Codex`: is the name of the bot")
        self.assertNotAddressed("```\nlog line\n```\nCodex, can you check?")

    def test_a_passing_mention_is_not_an_address(self):
        self.assertNotAddressed("I spoke with Codex")
        self.assertNotAddressed("")
        self.assertIsNone(alias_address_at("Codex: hi", "", PEERS))


class TestAliasGateRouting(unittest.TestCase):
    """The channel reads the gate the same way for itself and for its peers."""

    def test_an_alias_address_still_starts_a_turn(self):
        channel = make_channel()
        self.assertIsNotNone(run(channel.handle_event(event("Hermes, status please"))))

    def test_a_pasted_output_does_not_start_a_turn(self):
        channel = make_channel()
        paste = "here is the output\nHermes:\n[Hermes] State store: ready"
        self.assertIsNone(run(channel.handle_event(event(paste))))

    def test_a_fenced_block_does_not_start_a_turn(self):
        channel = make_channel()
        self.assertIsNone(run(channel.handle_event(event("```\nHermes: ready\n```"))))

    def test_a_pasted_label_does_not_name_a_peer_first(self):
        # A person names this bot by handle; the paste below names Codex only as a label, so
        # Codex is not "named first" and this bot acts (limits.multi_mention: first).
        channel = make_channel()
        text = "@HermesBot what does this mean?\nCodex: State store: ready"
        self.assertIsNone(channel._peer_named_first(text))
        self.assertEqual(channel._peers_waiting(text), [])
        reply = run(channel.handle_event(event(
            text, author_id=ADMIN_ID, username="alice_admin", is_bot=False)))
        self.assertIsNotNone(reply)

    def test_strip_mention_keeps_the_pasted_content(self):
        channel = make_channel()
        self.assertEqual(channel.strip_mention("Hermes: status please"), "status please")
        self.assertEqual(channel.strip_mention("@HermesBot see this:\nHermes: ready"),
                         "see this: Hermes: ready")


if __name__ == "__main__":
    unittest.main()
