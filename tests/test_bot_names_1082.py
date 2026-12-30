"""Acceptance tests for #1082: a bot's alias and its Telegram handle are one bot.

An ``ASSIGN:`` line names a bot by its handle. The start check compared that text with the
bot's alias, so a bot refused the work it had just been assigned.
"""

from __future__ import annotations

import tempfile
import unittest

from swarmly.state import keys as K
from swarmly.telegram import bot_names
from tests.aio import run
from tests.test_build_record_1067 import (GROUP, HANDLES, ITEM, T1, T2, BuildRecordCase,
                                          work_link)


class BotNameCase(BuildRecordCase):
    def assign(self, line, thread=T1):
        coord = self.channels["Claudebot"]

        async def go():
            coord.state_link.note_reply(GROUP, thread, line)
            await self.drain(coord.state_link)
        run(go())
        self.refresh()

    def refresh(self):
        for ch in self.channels.values():
            run(ch.state_link.store.refresh())

    def assignees(self, thread=T1):
        data = self.channels["Claudebot"].state_link.store.read(K.topic(thread)) or {}
        return [row.get("agent") for link in data.get("links") or ()
                for row in link.get("assignees") or ()]

    def publish(self, alias, handle):
        store = self.channels[alias].state_link.store
        profile = dict(store.read(K.agent(alias, "profile")) or {})
        profile.update(alias=alias, handle=handle)
        run(store.write(K.agent(alias, "profile"), profile))
        self.refresh()


class OwnAssignmentTests(BotNameCase):
    def test_a_bot_assigned_by_handle_starts_its_own_work(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.start_swarm(tmp, topics=((T1, "Build 1067", (work_link(assignees=()),)),))
            self.assign("ASSIGN: @CodexBot #1067 as developer")
            self.handoff("Codex", f"@CodexBot: build {ITEM}.", T1, 101)
            self.assertEqual(len(self.adapters["Codex"].prompts), 1,
                             "the bot refused the work it was assigned")
            self.assertEqual(self.build_record("Codex").get("agent"), "Codex")

    def test_an_assignment_stored_with_the_handle_before_the_upgrade_starts(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.start_swarm(tmp, topics=(
                (T1, "Build 1067", (work_link(assignees=("CodexBot",)),)),))
            self.handoff("Codex", f"@CodexBot: build {ITEM}.", T1, 101)
            self.assertEqual(len(self.adapters["Codex"].prompts), 1)

    def test_another_bot_is_still_refused_for_either_spelling(self):
        for stored in ("Hermes", "HermesBot"):
            with self.subTest(stored=stored), tempfile.TemporaryDirectory() as tmp:
                self.start_swarm(tmp, topics=(
                    (T1, "Build 1067", (work_link(assignees=(stored,)),)),))
                self.handoff("Codex", f"@CodexBot: build {ITEM}.", T1, 101)
                self.assertEqual(self.adapters["Codex"].prompts, [])
                self.assertTrue(any("not started" in text and "Hermes" in text
                                    for text in self.sent_texts("Codex")))

    def test_an_assignment_in_another_topic_still_refuses_another_bot(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.start_swarm(tmp, topics=(
                (T1, "Build 1067", (work_link(assignees=("HermesBot",)),)),
                (T2, "Other work", ())))
            self.handoff("Codex", f"@CodexBot: build {ITEM}.", T2, 101)
            self.assertEqual(self.adapters["Codex"].prompts, [])


class RegistryNameTests(BotNameCase):
    def test_an_assign_by_handle_stores_the_alias(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.start_swarm(tmp, topics=((T1, "Build 1067", (work_link(assignees=()),)),))
            self.assign("ASSIGN: @CodexBot #1067 as developer")
            self.assertEqual(self.assignees(), ["Codex"])
            data = self.channels["Claudebot"].state_link.store.read(K.topic(T1))
            self.assertNotIn("CodexBot", data["agents"])

    def test_assigning_again_turns_a_stored_handle_into_the_alias(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.start_swarm(tmp, topics=(
                (T1, "Build 1067", (work_link(assignees=("CodexBot",)),)),))
            self.assign("ASSIGN: @Codex #1067 as developer")
            self.assertEqual(self.assignees(), ["Codex"], "one bot is listed twice")

    def test_a_second_developer_is_refused_beside_a_stored_handle(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.start_swarm(tmp, topics=(
                (T1, "Build 1067", (work_link(assignees=("HermesBot",)),)),))
            self.assign("ASSIGN: @CodexBot #1067 as developer")
            self.assertEqual(self.assignees(), ["HermesBot"])

    def test_an_unknown_name_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.start_swarm(tmp, topics=((T1, "Build 1067", (work_link(assignees=()),)),))
            self.assign("ASSIGN: @NoSuchBot #1067 as developer")
            self.assertEqual(self.assignees(), [])
            self.assertTrue(any("NoSuchBot is not a bot this swarm knows" in text
                                for text in self.sent_texts("Claudebot")))

    def test_unlinking_by_handle_removes_the_assignment(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.start_swarm(tmp, topics=(
                (T1, "Build 1067", (work_link(assignees=("CodexBot",)),)),))
            ops = self.channels["Claudebot"].state_link._ops(T1)
            topic = ops.topic(T1)
            ops.unlink_agent(topic, "Codex", "admin")
            self.assertEqual(topic.links[0].assignees, [])


class ResolveTests(BotNameCase):
    def test_every_spelling_of_every_bot_resolves_to_its_alias_everywhere(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.start_swarm(tmp, topics=((T1, "Build 1067", ()),))
            for channel in self.channels.values():
                for alias, handle in HANDLES.items():
                    for name in (alias, alias.lower(), handle, f"@{handle}", handle.upper()):
                        self.assertEqual(bot_names.resolve(channel, name), (alias, ""))
                    self.assertTrue(bot_names.same_bot(channel, alias, f"@{handle}"))
                self.assertFalse(bot_names.same_bot(channel, "Codex", "HermesBot"))
                self.assertFalse(bot_names.same_bot(channel, "", ""))

    def test_a_handle_two_bots_publish_names_neither(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.start_swarm(tmp, topics=((T1, "Build 1067", (work_link(assignees=()),)),))
            self.publish("Codex", "@SharedBot")
            self.publish("Hermes", "@SharedBot")
            alias, why = bot_names.resolve(self.channels["Claudebot"], "@SharedBot")
            self.assertEqual(alias, "")
            self.assertIn("more than one bot", why)
            self.assign("ASSIGN: @SharedBot #1067 as developer")
            self.assertEqual(self.assignees(), [])


if __name__ == "__main__":
    unittest.main()
