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

    def test_code_inside_a_framing_line_keeps_it_framing(self):
        # Review of #514: a backtick in the first addressee line or a quote dropped the next.
        self.assertAddressed("Antigravity: fix `foo`\nCodex: review it")
        self.assertAddressed("> `Codex` said hi\nCodex: can you confirm?")
        self.assertAddressed("Codex: run `ls`")

    def test_html_code_spans_address_nobody(self):
        self.assertNotAddressed("<code>Codex: ready</code>")
        self.assertNotAddressed("<pre>\nCodex: ready\n</pre>")
        self.assertNotAddressed("<pre>log</pre>\nCodex, can you check?")

    def test_only_a_bot_banner_or_an_envelope_is_bracket_framing(self):
        self.assertAddressed("[Antigravity] round 2\nCodex: go")
        self.assertAddressed("[a2a v1.1] NOTE to=Codex\nCodex: go")
        self.assertNotAddressed("[2026-10-29 12:00:00] INFO started\nCodex: ready")
        self.assertNotAddressed("[x] done\nCodex: next")

    def test_crlf_offsets_are_exact(self):
        text = "[Hermes] hi\r\n\r\n  Codex: go"
        at = alias_address_at(text, "Codex", PEERS)
        self.assertEqual(text[at:at + 5], "Codex")
        self.assertIsNone(alias_address_at("hello\r\nCodex: go", "Codex", PEERS))

    def test_an_alias_is_not_a_prefix_of_another(self):
        self.assertNotAddressed("CodexPro: review it")
        self.assertAddressed("CODEX: review it")

    def test_a_unicode_alias(self):
        peers = ("Ελένη", "Codex")
        self.assertIsNotNone(alias_address_at("ελένη, καλημέρα", "Ελένη", peers))
        self.assertIsNotNone(alias_address_at("Ελένη: one\nCodex: two", "Codex", peers))
        self.assertIsNone(alias_address_at("γεια\nΕλένη: ready", "Ελένη", peers))

    def test_a_long_line_of_handles_is_read_in_linear_time(self):
        # The first _HANDLES_ONLY backtracked 2^n ways on "@a @b … prose" (CI hung on it).
        import time
        line = "@a " * 40 + "then some prose"
        started = time.monotonic()
        self.assertNotAddressed(line + "\nCodex: go")
        self.assertAddressed("@a, @b : @c\nCodex: go")
        self.assertLess(time.monotonic() - started, 1.0)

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

    def test_two_opening_addressees_keep_their_order(self):
        # limits.multi_mention: first -- the first opening alias acts, the second waits.
        channel = make_channel()
        self.assertIsNone(channel._peer_named_first("Hermes: do A\nCodex: do B"))
        self.assertEqual(channel._peers_waiting("Hermes: do A\nCodex: do B"), ["Codex"])
        self.assertEqual(channel._peer_named_first("Codex: do A\nHermes: do B"), "Codex")

    def test_strip_mention_keeps_the_pasted_content(self):
        channel = make_channel()
        self.assertEqual(channel.strip_mention("Hermes: status please"), "status please")
        self.assertEqual(channel.strip_mention("@HermesBot see this:\nHermes: ready"),
                         "see this: Hermes: ready")


if __name__ == "__main__":
    unittest.main()
