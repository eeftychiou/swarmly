"""A turn records project, role, adapter and account at turn time (§7.2, slice 6.3 / #699).

The four billing-context fields are read when the turn starts, not when the reply comes
back: a role or membership change while the model runs must not rewrite what the turn was.
General and unbound topics keep ``""`` for the project and role; adapter and account are
bot-level and recorded on every turn the bot takes.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from swarmly.telegram import usage as us
from swarmly.telegram.adapters.base import AdapterReply
from tests.aio import run
from tests.test_telegram_channel import ADMIN_ID, GROUP, event, make_channel, make_config
from tests.test_transport_enforcement import Recording

TOPIC = 9400


class ContextRecording(Recording):
    """A runtime that can change the project record while its turn is running."""

    def __init__(self, reply="on it", on_respond=None):
        super().__init__(reply)
        self.on_respond = on_respond

    async def respond(self, message):
        if self.on_respond is not None:
            self.on_respond()
        return await super().respond(message)


class TurnContextTests(unittest.TestCase):
    def channel(self, *, alias="DeepSeek", adapter_type="dsh", members=None,
                roles=("developer",), role=None, on_respond=None):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        members = members if members is not None else {alias: {"roles": list(roles)}}
        agent = {"name": f"{alias}Bot", "alias": alias}
        if role is not None:
            agent["role"] = role
        config = make_config(
            agent=agent,
            adapter={"type": adapter_type},
            projects={"app": {"repo": "org/app", "topics": [TOPIC],
                              "members": members}},
        )
        config.source_path = Path(tmp.name) / "config.yaml"
        # The ledger lives beside the config (state dir follows the bus root), not in the
        # checkout: one test's rows must not become the next test's history.
        config.bus.repo = str(tmp.name)
        adapter = ContextRecording(on_respond=on_respond)
        channel = make_channel(config, adapter=adapter)
        channel._topic_adapter = lambda workdir, suffix: adapter
        return channel, adapter

    def turn(self, channel, *, thread_id=TOPIC, message_id=11):
        name = channel.config.identity.name
        run(channel.handle_event(event(
            f"@{name} build it", author_id=ADMIN_ID, username="admin", is_bot=False,
            thread_id=thread_id, message_id=message_id)))
        return channel.usage_ledger().entries[-1]

    def test_a_project_turn_records_project_role_adapter_and_account(self):
        channel, _ = self.channel()
        row = self.turn(channel)
        self.assertEqual((row.project, row.role, row.adapter, row.account),
                         ("app", "developer", "dsh", "deepseek-api"))

    def test_every_role_the_project_gives_the_bot_is_recorded(self):
        channel, _ = self.channel(roles=("developer", "qa-tester"))
        row = self.turn(channel)
        self.assertEqual(row.role, "developer,qa-tester")

    def test_general_records_no_project_or_role_but_keeps_adapter_and_account(self):
        channel, _ = self.channel()
        row = self.turn(channel, thread_id=None)
        self.assertEqual((row.project, row.role, row.adapter, row.account),
                         ("", "", "dsh", "deepseek-api"))

    def test_a_bot_with_no_billing_account_records_an_empty_account(self):
        channel, _ = self.channel(alias="Hermes")
        row = self.turn(channel)
        self.assertEqual((row.project, row.role, row.adapter, row.account),
                         ("app", "developer", "dsh", ""))

    def test_the_role_is_read_at_turn_start_not_after_the_model_replies(self):
        holder = {}

        def changed():
            project = holder["channel"].router.project_for(GROUP, TOPIC)
            project.members["DeepSeek"]["roles"] = ["reviewer"]

        channel, _ = self.channel(on_respond=changed)
        holder["channel"] = channel
        row = self.turn(channel)
        self.assertEqual(row.role, "developer")

    def test_a_project_with_no_members_keeps_the_agent_role(self):
        channel, _ = self.channel(members={}, role="coordinator")
        context = channel._turn_context(event(
            "@DeepSeekBot hi", author_id=ADMIN_ID, username="admin", is_bot=False,
            thread_id=TOPIC))
        self.assertEqual((context["project"], context["role"]), ("app", "coordinator"))

    def test_a_readable_role_records_the_loaded_name_not_the_configured_casing(self):
        channel, _ = self.channel(members={}, role="Reviewer")
        self.assertEqual(channel._role_name(), "reviewer")
        context = channel._turn_context(event(
            "@DeepSeekBot hi", author_id=ADMIN_ID, username="admin", is_bot=False,
            thread_id=TOPIC))
        self.assertEqual((context["project"], context["role"]), ("app", "reviewer"))

    def test_an_unreadable_role_file_records_the_configured_role_name(self):
        channel, _ = self.channel(members={}, role="ghost-role")
        self.assertEqual(channel._role_name(), "ghost-role (unreadable)")
        context = channel._turn_context(event(
            "@DeepSeekBot hi", author_id=ADMIN_ID, username="admin", is_bot=False,
            thread_id=TOPIC))
        self.assertEqual((context["project"], context["role"]), ("app", "ghost-role"))

    def test_a_bot_the_project_does_not_list_keeps_the_agent_role(self):
        channel, _ = self.channel(
            members={"OtherBot": {"roles": ["developer"]}}, role="qa-tester")
        context = channel._turn_context(event(
            "@DeepSeekBot hi", author_id=ADMIN_ID, username="admin", is_bot=False,
            thread_id=TOPIC))
        self.assertEqual((context["project"], context["role"]), ("app", "qa-tester"))

    def test_a_raised_turn_records_the_context_captured_at_turn_start(self):
        holder = {}

        def boom():
            project = holder["channel"].router.project_for(GROUP, TOPIC)
            project.members["DeepSeek"]["roles"] = ["reviewer"]
            raise RuntimeError("the CLI died mid-turn")

        channel, _ = self.channel(on_respond=boom)
        holder["channel"] = channel
        row = self.turn(channel)
        self.assertEqual(row.outcome, us.ERROR)
        self.assertEqual((row.project, row.role, row.adapter, row.account),
                         ("app", "developer", "dsh", "deepseek-api"))

    def test_a_price_book_failure_blanks_only_the_account(self):
        channel, _ = self.channel()
        with mock.patch("swarmly.telegram.prices.effective_book",
                        side_effect=RuntimeError("boom")):
            context = channel._turn_context(event(
                "@DeepSeekBot hi", author_id=ADMIN_ID, username="admin", is_bot=False,
                thread_id=TOPIC))
        self.assertEqual(context, {"project": "app", "role": "developer",
                                   "adapter": "dsh", "account": ""})

    def test_a_project_lookup_failure_blanks_only_project_and_role(self):
        channel, _ = self.channel()
        with mock.patch.object(channel.router, "project_for",
                               side_effect=RuntimeError("boom")):
            context = channel._turn_context(event(
                "@DeepSeekBot hi", author_id=ADMIN_ID, username="admin", is_bot=False,
                thread_id=TOPIC))
        self.assertEqual(context, {"project": "", "role": "",
                                   "adapter": "dsh", "account": "deepseek-api"})

    def test_record_turn_without_a_captured_context_reads_it_itself(self):
        channel, _ = self.channel()
        row = channel.record_turn(
            started=1.0, ended=2.0,
            event=event("@DeepSeekBot hi", author_id=ADMIN_ID, username="admin",
                        is_bot=False, thread_id=TOPIC),
            reply=AdapterReply(text="ok"))
        self.assertEqual((row.project, row.role, row.adapter, row.account),
                         ("app", "developer", "dsh", "deepseek-api"))


if __name__ == "__main__":      # pragma: no cover
    unittest.main()
