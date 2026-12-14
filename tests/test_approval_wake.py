"""Admin ``/approve`` starts the coordinator's merge turn (#691).

Observed on #690: ``/approve`` was recorded and answered by the transport, and the handler
returned before routing, so no coordinator turn ran and the already-approved PR waited until
the admin asked why. Now the recorded approval starts a coordinator turn in the same topic
through the normal turn path (``run_transport_turn``); the coordinator still runs the merge
gate itself, so a missing verdict or red CI fails the merge cleanly.
"""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path

from swarmly.state import keys as K
from tests.aio import run
from tests.test_governance_approvals import HEAD, _make_store_channel
from tests.test_state_store import Clock, FakeGroup
from tests.test_telegram_channel import ADMIN_ID, GROUP, event
from tests.test_transport_enforcement import Recording

TOPIC = 9411


class ApprovalWakeTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.clock = Clock()
        self.group = FakeGroup(self.clock)

    def channel(self, alias="Reasonix", role="coordinator", adapter=None):
        folder = Path(self._tmp.name) / alias
        folder.mkdir(exist_ok=True)
        channel = _make_store_channel(
            tmp_dir=folder, alias=alias, bot_name=f"{alias}Bot", role=role,
            group=self.group, peers={},
        )
        if adapter is not None:
            channel.adapter = adapter
            channel._adapter_for = lambda chat_id, thread_id: adapter
        return channel

    def approve(self, message_id=21):
        return event(f"/approve eeftychiou/swarmly#547 {HEAD}", author_id=ADMIN_ID,
                     username="admin", is_bot=False, thread_id=TOPIC, chat_id=GROUP,
                     message_id=message_id)

    def test_an_admin_approval_wakes_the_coordinator_turn(self):
        adapter = Recording("on it")
        channel = self.channel(adapter=adapter)

        async def go():
            await channel.state_link.store.start()
            await channel.state_link.store.claim_lease(600)
            await channel.handle_event(self.approve())
            pending = [t for t in channel._self_tasks if not t.done()]
            self.assertTrue(pending, "the approval scheduled no coordinator wake")
            await asyncio.gather(*pending)

        run(go())
        self.assertEqual(len(adapter.prompts), 1, adapter.prompts)
        prompt = adapter.prompts[0]
        self.assertIn("Admin approval recorded", prompt)
        self.assertIn("eeftychiou/swarmly#547", prompt)
        self.assertIn(HEAD, prompt)                 # the full head the admin approved
        self.assertIn("merge gate", prompt)         # the gate stays the coordinator's job
        # The transport's own reply to the admin still goes out.
        self.assertIn("Approved eeftychiou/swarmly#547",
                      channel._test_sender.sent[0]["text"])

    def test_a_non_coordinator_records_the_approval_without_waking_itself(self):
        adapter = Recording("on it")
        codex = self.channel(alias="Codex", role="developer", adapter=adapter)

        async def go():
            await codex.state_link.store.start()
            await codex.handle_event(self.approve())

        run(go())
        stored = codex.state_link.store.read(K.GOVERNANCE_APPROVALS)
        self.assertIsNotNone(stored, "the non-coordinator did not record the approval")
        self.assertEqual(adapter.prompts, [])       # it is not the one that merges
        self.assertEqual([t for t in codex._self_tasks if not t.done()], [])


if __name__ == "__main__":      # pragma: no cover
    unittest.main()
