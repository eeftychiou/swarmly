"""A resumed Claude session's cost and size (9 Dec: the coordinator's token usage).

Claude Code restores a session's running cost on ``--resume``, so ``total_cost_usd`` from a
resumed turn is the whole session's bill. The ledger summed those and reported $1,552 for a
day of turns that cost $18. And every turn re-reads the whole session, so its size, and what
each message adds to it, is the cost of a turn.
"""

import asyncio
import json
import tempfile
import unittest
from pathlib import Path

from swarmly.telegram.adapters.claude import COMPACT_WINDOW, ClaudeThreadAdapter
from swarmly.telegram.usage import Entry
from tests.test_channel_rules import topic_message
from tests.test_claude_adapter import FakeProcess, ScriptedRunner


def result(total: float) -> FakeProcess:
    return FakeProcess(json.dumps({"type": "result", "subtype": "success", "is_error": False,
                                   "result": "ok", "session_id": "s", "num_turns": 1,
                                   "total_cost_usd": total}).encode())


class TurnCostTests(unittest.TestCase):
    def adapter(self, totals, state_dir=None):
        claude = ClaudeThreadAdapter("Claude", ClaudeThreadAdapter.default_settings(),
                                     runner=ScriptedRunner(*(result(t) for t in totals)))
        if state_dir is not None:
            claude.use_state_file(Path(state_dir) / "claude-sessions-claude.json")
        return claude

    @staticmethod
    def cost(reply):
        return Entry.from_reply(alias="Claude", started=0, ended=1, topic="tg-1",
                                reply=reply).cost_usd

    def test_each_turn_records_its_own_share_of_the_session(self):
        with tempfile.TemporaryDirectory() as tmp:
            claude = self.adapter([0.40, 0.46, 0.50], tmp)
            message = topic_message()
            first, second, third = (asyncio.run(claude.respond(message)) for _ in range(3))
            self.assertAlmostEqual(self.cost(first), 0.40)    # a new session: all of it
            self.assertAlmostEqual(self.cost(second), 0.06)
            self.assertAlmostEqual(self.cost(third), 0.04)
            self.assertAlmostEqual(third.meta["session_cost_usd"], 0.50)
            self.assertNotIn("total_cost_usd", third.meta)

    def test_the_last_total_survives_a_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            message = topic_message()
            asyncio.run(self.adapter([1.00], tmp).respond(message))
            again = self.adapter([1.25], tmp)
            self.assertAlmostEqual(self.cost(asyncio.run(again.respond(message))), 0.25)

    def test_an_existing_session_with_no_known_total_is_unknown_not_its_whole_bill(self):
        with tempfile.TemporaryDirectory() as tmp:
            message = topic_message()
            claude = self.adapter([9.0], tmp)
            claude._known.add(claude.topic_session(message.context_id))   # made before
            self.assertIsNone(self.cost(asyncio.run(claude.respond(message))))

    def test_a_session_that_started_over_counts_from_zero(self):
        claude = self.adapter([5.0, 0.3])
        message = topic_message()
        asyncio.run(claude.respond(message))
        self.assertAlmostEqual(self.cost(asyncio.run(claude.respond(message))), 0.3)


class CompactWindowTests(unittest.TestCase):
    def test_a_topic_session_compacts_at_the_window(self):
        claude = ClaudeThreadAdapter("Claude", ClaudeThreadAdapter.default_settings())
        self.assertEqual(claude.environment({})["CLAUDE_CODE_AUTO_COMPACT_WINDOW"],
                         COMPACT_WINDOW)

    def test_extra_env_sets_another_window(self):
        settings = ClaudeThreadAdapter.default_settings()
        settings.extra_env = {"CLAUDE_CODE_AUTO_COMPACT_WINDOW": "400000"}
        claude = ClaudeThreadAdapter("Claude", settings)
        self.assertEqual(claude.environment({})["CLAUDE_CODE_AUTO_COMPACT_WINDOW"], "400000")

    def test_the_window_reaches_a_sandboxed_run(self):
        from swarmly.telegram.sandbox import RUN_ENV
        self.assertIn("CLAUDE_CODE_AUTO_COMPACT_WINDOW", RUN_ENV)


if __name__ == "__main__":
    unittest.main()
