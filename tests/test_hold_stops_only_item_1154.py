"""Acceptance tests for #1154: a coordinator's hold stops only the held item's build.

Driven through the public paths: a developer's ``handle_event`` while a build turn runs, and
the coordinator's reply/control lines applied through the state link.
"""

from __future__ import annotations

import asyncio
import tempfile
import unittest

from swarmly.state.records import Assignment, Link, now_iso
from tests.aio import run
from tests.test_build_record_1067 import (
    GROUP,
    REPO,
    T1,
    BuildRecordCase,
)
from tests.test_telegram_channel import event


def _work_link(number, link_id, assignees=("Hermes",)):
    stamp = now_iso()
    return Link(
        id=link_id, provider="github", kind="issue",
        ref=f"https://github.com/{REPO}/issues/{number}", role="work",
        title=f"#{number}", status="open", phase="development", phase_at=stamp,
        assignees=[Assignment(agent=a, role="developer", assigned_by="Claudebot",
                              assigned_at=stamp) for a in assignees],
        added_by="Claudebot", added_at=stamp, updated_by="Claudebot", updated_at=stamp)


class HoldStopsOnlyHeldItemTests(BuildRecordCase):
    def _two_items(self, tmp):
        topics = ((T1, "Build 1067 and 1068",
                   (_work_link(1067, "L1"), _work_link(1068, "L2"))),)
        return self.start_swarm(tmp, topics=topics)

    def _coordinator_message(self, text, message_id):
        return self.channels["Hermes"].handle_event(event(
            text, author_id=303, username="Claude_obot", is_bot=True,
            thread_id=T1, message_id=message_id))

    def test_phase_blocked_for_another_item_keeps_the_build_running(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._two_items(tmp)
            hermes = self.channels["Hermes"]
            adapter = self.adapters["Hermes"]
            adapter.gate = asyncio.Event()

            async def go():
                running = asyncio.ensure_future(hermes.handle_event(event(
                    f"@HermesBot: build {REPO}#1067.", author_id=303,
                    username="Claude_obot", is_bot=True, thread_id=T1, message_id=101)))
                await adapter.started.wait()
                await self._coordinator_message(
                    "PHASE: #1068 blocked — waits for #1067 to merge", 102)
                await asyncio.sleep(0)
                self.assertFalse(
                    adapter.cancelled,
                    "PHASE: #1068 blocked stopped the running build of #1067")
                adapter.gate.set()
                await running

            run(go())
            self.assertEqual(len(adapter.prompts), 1)

    def test_phase_blocked_for_the_built_item_stops_its_build(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._two_items(tmp)
            hermes = self.channels["Hermes"]
            adapter = self.adapters["Hermes"]
            adapter.gate = asyncio.Event()

            async def go():
                running = asyncio.ensure_future(hermes.handle_event(event(
                    f"@HermesBot: build {REPO}#1067.", author_id=303,
                    username="Claude_obot", is_bot=True, thread_id=T1, message_id=111)))
                await adapter.started.wait()
                await self._coordinator_message(
                    "PHASE: #1067 blocked — handed back", 112)
                await asyncio.sleep(0)
                self.assertTrue(
                    adapter.cancelled,
                    "PHASE: #1067 blocked did not stop the running build of #1067")
                adapter.gate.set()
                try:
                    await running
                except asyncio.CancelledError:
                    pass

            run(go())

    def test_words_alone_stop_no_build(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._two_items(tmp)
            hermes = self.channels["Hermes"]
            adapter = self.adapters["Hermes"]
            adapter.gate = asyncio.Event()

            async def go():
                running = asyncio.ensure_future(hermes.handle_event(event(
                    f"@HermesBot: build {REPO}#1067.", author_id=303,
                    username="Claude_obot", is_bot=True, thread_id=T1, message_id=121)))
                await adapter.started.wait()
                await self._coordinator_message(
                    "#1068 is on hold until #1067 merges", 122)
                await asyncio.sleep(0)
                self.assertFalse(
                    adapter.cancelled,
                    "a prose hold with no control line stopped a running build")
                await self._coordinator_message(
                    "Please wait for #1068 to merge before continuing.", 123)
                await asyncio.sleep(0)
                self.assertFalse(
                    adapter.cancelled,
                    "control words alone stopped a running build")
                adapter.gate.set()
                await running

            run(go())
            self.assertEqual(len(adapter.prompts), 1)

    def test_unassign_stops_the_unassigned_items_running_build(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._two_items(tmp)
            hermes = self.channels["Hermes"]
            adapter = self.adapters["Hermes"]
            coord = self.channels["Claudebot"]

            async def go():
                adapter.gate = asyncio.Event()
                running = asyncio.ensure_future(hermes.handle_event(event(
                    f"@HermesBot: build {REPO}#1067.", author_id=303,
                    username="Claude_obot", is_bot=True, thread_id=T1, message_id=131)))
                await adapter.started.wait()
                coord.state_link.note_reply(
                    GROUP, T1, "UNASSIGN: @Hermes #1067 as developer")
                await self.drain(coord.state_link)
                notice = next(
                    (text for text in self.sent_texts("Claudebot")
                     if "Hermes was unassigned" in text),
                    None)
                self.assertIsNotNone(notice, self.sent_texts("Claudebot"))
                await hermes.handle_event(event(
                    notice, author_id=303, username="Claude_obot", is_bot=True,
                    thread_id=T1, message_id=132))
                await asyncio.sleep(0)
                self.assertTrue(
                    adapter.cancelled,
                    "UNASSIGN did not stop the unassigned bot's running build")
                adapter.gate.set()
                try:
                    await running
                except asyncio.CancelledError:
                    pass

            run(go())


if __name__ == "__main__":
    unittest.main()
