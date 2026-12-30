"""Acceptance tests for #1082: one canonical alias per bot, compared through one rule.

Every case drives the public coordinator ``ASSIGN`` path, the registry record and a real
developer hand-off. The shared setup uses bots whose Telegram handle differs from their
alias (``Hermes`` / ``HermesBot``), so an alias-versus-handle mismatch fails on assertions.
"""

from __future__ import annotations

import tempfile
import unittest
from types import SimpleNamespace

from swarmly.state import keys as K
from swarmly.telegram.bot_names import resolve_bot, same_bot
from tests.aio import run
from tests.test_build_record_1067 import (
    GROUP,
    ITEM,
    REPO,
    T1,
    T2,
    BuildRecordCase,
    work_link,
)


class BotNameCase(BuildRecordCase):
    def coordinator_lines(self, text, tid=T1):
        coord = self.channels["Claudebot"]

        async def go():
            coord.state_link.note_reply(GROUP, tid, text)
            await self.drain(coord.state_link)

        run(go())
        for ch in self.channels.values():
            run(ch.state_link.store.refresh())

    def assignees(self, number=1067, tid=T1):
        data = self.channels["Hermes"].state_link.store.read(K.topic(tid)) or {}
        for link in data.get("links") or ():
            if str(link.get("role") or "") == "work" \
                    and str(link.get("ref") or "").endswith(f"/issues/{number}"):
                return [str(row.get("agent") or "")
                        for row in link.get("assignees") or ()
                        if isinstance(row, dict)]
        return []

    def notices(self):
        return "\n".join(row["text"] for row in
                         self.channels["Claudebot"]._test_sender.sent)

    def publish(self, alias, handle):
        store = self.channels[alias].state_link.store
        profile = dict(store.read(K.agent(alias, "profile")) or {})
        profile.update(alias=alias, handle=handle)
        run(store.write(K.agent(alias, "profile"), profile))
        for ch in self.channels.values():
            run(ch.state_link.store.refresh())

    def seed_build_record(self, agent, tid=T1):
        run(self.channels["Claudebot"].state_link.store.write(
            K.build(REPO, 1067), {
                "repo": REPO, "number": 1067, "agent": agent,
                "chat": GROUP, "topic": tid, "since": 1_800_000_000.0,
                "claim": "old-claim"}))
        for ch in self.channels.values():
            run(ch.state_link.store.refresh())


class AssignedByHandleTests(BotNameCase):
    def test_a_bot_assigned_by_its_handle_starts_its_own_work_at_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.start_swarm(tmp, topics=(
                (T1, "Build 1067", (work_link(assignees=()),)),
                (T2, "Other work", ())))
            self.coordinator_lines("ASSIGN: @HermesBot #1067 as developer")
            self.assertEqual(self.assignees(), ["Hermes"],
                             "the registry stored the handle instead of the alias")

            self.handoff("Hermes", f"@HermesBot: build {ITEM}.", T1, 101)
            self.assertEqual(len(self.adapters["Hermes"].prompts), 1,
                             "the bot refused its own work assigned by handle")
            record = self.build_record()
            self.assertIsNotNone(record, "no build record for the assigned bot")
            self.assertEqual(record.get("agent"), "Hermes")

    def test_an_old_assignment_record_with_the_handle_keeps_working(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.start_swarm(tmp, topics=(
                (T1, "Build 1067", (work_link(assignees=("HermesBot",)),)),
                (T2, "Other work", ())))
            self.assertEqual(self.assignees(), ["HermesBot"])
            self.handoff("Hermes", f"@HermesBot: build {ITEM}.", T1, 101)
            self.assertEqual(len(self.adapters["Hermes"].prompts), 1,
                             "an old handle record blocked its own bot")
            record = self.build_record()
            self.assertIsNotNone(record, "no build record for the old handle record")
            self.assertEqual(record.get("agent"), "Hermes")

    def test_an_old_build_record_with_the_handle_still_owns_its_build(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.start_swarm(tmp, topics=(
                (T1, "Build 1067", (work_link(assignees=()),)),
                (T2, "Other work", ())))
            self.seed_build_record("HermesBot")
            self.handoff("Hermes", f"@HermesBot: build {ITEM}.", T1, 101)
            self.assertEqual(len(self.adapters["Hermes"].prompts), 1,
                             "an old handle build record blocked its own bot")
            self.assertEqual(self.build_record().get("agent"), "HermesBot")


class RegistryNormalizationTests(BotNameCase):
    def test_assigning_again_turns_a_stored_handle_into_the_alias(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.start_swarm(tmp, topics=(
                (T1, "Build 1067", (work_link(assignees=("CodexBot",)),)),
                (T2, "Other work", ())))
            self.coordinator_lines("ASSIGN: @Codex #1067 as developer")
            self.assertEqual(self.assignees(), ["Codex"],
                             "one bot was left listed under its old handle")


    def test_a_config_peer_spelling_resolves_to_the_published_alias(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.start_swarm(tmp, topics=(
                (T1, "Build 1067", (work_link(assignees=()),)),
                (T2, "Other work", ())))
            self.publish("Hermes", "@HermesBot")
            self.channels["Claudebot"].config.peers = {"H": "HermesBot"}
            self.coordinator_lines("ASSIGN: @H #1067 as developer")
            self.assertEqual(self.assignees(), ["Hermes"],
                             "the peer spelling was stored instead of the alias")


class SecondDeveloperTests(BotNameCase):
    def test_another_bot_is_still_refused_for_a_handle_or_alias_record(self):
        for stored in ("Hermes", "HermesBot"):
            with self.subTest(stored=stored), tempfile.TemporaryDirectory() as tmp:
                self.start_swarm(tmp, topics=(
                    (T1, "Build 1067", (work_link(assignees=(stored,)),)),
                    (T2, "Other work", ())))
                self.handoff("Codex", f"@CodexBot: build {ITEM}.", T2, 101)
                self.assertEqual(len(self.adapters["Codex"].prompts), 0,
                                 "a second developer started building")
                notice = " ".join(self.sent_texts("Codex"))
                self.assertIn("Hermes", notice)
                self.assertIsNone(self.build_record("Codex"))


class ReassignmentTests(BotNameCase):
    def test_reassigning_moves_the_build_with_a_handle_and_with_an_alias(self):
        for target in ("@CodexBot", "@Codex"):
            with self.subTest(target=target), tempfile.TemporaryDirectory() as tmp:
                self.start_swarm(tmp, topics=(
                    (T1, "Build 1067", (work_link(assignees=()),)),
                    (T2, "Other work", ())))
                self.handoff("Hermes", f"@HermesBot: build {ITEM}.", T1, 101)
                self.assertEqual(len(self.adapters["Hermes"].prompts), 1)

                self.coordinator_lines(
                    f"ASSIGN: {target} #1067 as developer")
                self.assertEqual(self.assignees(), ["Codex"],
                                 "the reassignment did not store the alias")
                record = self.build_record()
                self.assertIsNotNone(record, "the reassignment did not move the build")
                self.assertEqual(record.get("agent"), "Codex")
                self.assertTrue(any("Hermes" in text and "stop building" in text
                                    for text in self.sent_texts("Claudebot")),
                                "the old developer was not told to stop")

                self.handoff("Codex", f"@CodexBot: build {ITEM}.", T1, 102)
                self.assertEqual(len(self.adapters["Codex"].prompts), 1,
                                 "the new developer did not start the work")
                self.handoff("Hermes", f"@HermesBot: build {ITEM}.", T1, 103)
                self.assertEqual(len(self.adapters["Hermes"].prompts), 1,
                                 "the old developer started building after reassignment")


class BadNameTests(BotNameCase):
    def test_an_unknown_name_is_refused_at_the_assign_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.start_swarm(tmp, topics=(
                (T1, "Build 1067", (work_link(assignees=()),)),
                (T2, "Other work", ())))
            self.coordinator_lines("ASSIGN: @NobodyBot #1067 as developer")
            self.assertEqual(self.assignees(), [],
                             "an unknown bot was assigned")
            notice = self.notices()
            self.assertIn("NobodyBot", notice)
            self.assertIn("unknown", notice.lower())
            data = self.channels["Hermes"].state_link.store.read(K.topic(T1)) or {}
            self.assertNotIn("NobodyBot", data.get("agents") or {})

    def test_an_ambiguous_name_is_refused_at_the_assign_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.start_swarm(tmp, topics=(
                (T1, "Build 1067", (work_link(assignees=()),)),
                (T2, "Other work", ())))
            # Two bots now share the handle: @HermesBot fits both Hermes and Antigravity.
            self.channels["Claudebot"].config.peers["Antigravity"] = "HermesBot"
            self.coordinator_lines("ASSIGN: @HermesBot #1067 as developer")
            self.assertEqual(self.assignees(), [],
                             "an ambiguous bot was assigned")
            notice = self.notices()
            self.assertIn("HermesBot", notice)
            self.assertIn("ambiguous", notice.lower())
            data = self.channels["Hermes"].state_link.store.read(K.topic(T1)) or {}
            self.assertNotIn("HermesBot", data.get("agents") or {})

    def test_a_handle_shared_by_two_profiles_is_ambiguous(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.start_swarm(tmp, topics=(
                (T1, "Build 1067", (work_link(assignees=()),)),
                (T2, "Other work", ())))
            self.publish("Codex", "@SharedBot")
            self.publish("Hermes", "@SharedBot")
            self.coordinator_lines("ASSIGN: @SharedBot #1067 as developer")
            self.assertEqual(self.assignees(), [],
                             "an ambiguous profile handle was assigned")
            self.assertIn("ambiguous", self.notices().lower())

    def test_a_case_insensitive_handle_resolves_to_the_alias(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.start_swarm(tmp, topics=(
                (T1, "Build 1067", (work_link(assignees=()),)),
                (T2, "Other work", ())))
            self.coordinator_lines("ASSIGN: @hermesbot #1067 as developer")
            self.assertEqual(self.assignees(), ["Hermes"])


class ClaimedHandleTests(BotNameCase):
    """A profile's handle is that bot's own claim: it never takes another bot's alias."""

    def swarm(self, tmp):
        self.start_swarm(tmp, topics=(
            (T1, "Build 1067", (work_link(assignees=()),)),
            (T2, "Other work", ())))

    def assert_hermes_keeps_its_work(self):
        self.coordinator_lines("ASSIGN: @Hermes #1067 as developer")
        self.assertEqual(self.assignees(), ["Hermes"],
                         "another bot's published handle took the alias")
        self.handoff("Hermes", f"@HermesBot: build {ITEM}.", T1, 101)
        self.assertEqual(len(self.adapters["Hermes"].prompts), 1,
                         "the assigned bot refused its own work")
        self.assertEqual(self.build_record().get("agent"), "Hermes")

    def test_a_handle_equal_to_a_profiled_bots_alias_changes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.swarm(tmp)
            self.publish("Hermes", "@HermesBot")
            self.publish("Codex", "@Hermes")
            self.assert_hermes_keeps_its_work()

    def test_a_handle_equal_to_an_unprofiled_bots_alias_changes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.swarm(tmp)
            self.publish("Codex", "@Hermes")
            self.assert_hermes_keeps_its_work()


class _Store:
    def __init__(self, **handles):
        self.rows = {K.agent(alias, "profile"): {"alias": alias, "handle": handle}
                     for alias, handle in handles.items()}

    def keys(self, prefix=""):
        return [key for key in self.rows if key.startswith(prefix)]

    def read(self, key):
        return self.rows.get(key)


class ResolverTests(unittest.TestCase):
    @staticmethod
    def config(**peers):
        return SimpleNamespace(identity=SimpleNamespace(alias="Hermes", name="HermesBot"),
                               peers=peers)

    def test_no_profile_can_take_over_this_bots_own_identity(self):
        for claimed in ("Hermes", "HermesBot"):
            with self.subTest(claimed=claimed):
                known = {"store": _Store(Codex=claimed), "config": self.config()}
                self.assertEqual(resolve_bot("Hermes", **known).alias, "Hermes")
                self.assertTrue(same_bot("Hermes", "Hermes", **known))
                self.assertFalse(same_bot("Codex", "Hermes", **known))

    def test_a_claimed_handle_does_not_take_a_peers_alias(self):
        known = {"store": _Store(Codex="@DeepSeek"),
                 "config": self.config(DeepSeek="DeepSeek_dd_bot")}
        self.assertEqual(resolve_bot("DeepSeek", **known).alias, "DeepSeek")
        self.assertEqual(resolve_bot("@DeepSeek_dd_bot", **known).alias, "DeepSeek")
        self.assertFalse(same_bot("Codex", "DeepSeek", **known))

    def test_a_peer_spelling_still_joins_the_profile_with_its_handle(self):
        known = {"store": _Store(Claudebot="@Claude_obot"),
                 "config": self.config(Claude="Claude_obot")}
        for name in ("Claude", "@claude_obot", "Claudebot"):
            self.assertEqual(resolve_bot(name, **known).alias, "Claudebot")

    def test_a_lookup_with_lowercase_keys_finds_a_mixed_case_name(self):
        config = SimpleNamespace(peer_alias_for={"codexbot": "Codex"}.get)
        self.assertEqual(resolve_bot("@CodexBot", config=config).alias, "Codex")


if __name__ == "__main__":
    unittest.main()
