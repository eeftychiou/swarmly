"""The Reasonix (DeepSeek) adapter: a one-shot ``reasonix run`` per message, always with a
permission mode (a headless run cannot answer Reasonix's default ``ask``)."""

import unittest
from tempfile import TemporaryDirectory

from swarmly.telegram.adapters import ReasonixAdapter, build_adapter
from swarmly.telegram.config import AgentConfig, model_problem


def config(tmp, **adapter):
    return AgentConfig.from_dict({
        "agent": {"name": "deepseek_bot", "alias": "DeepSeek", "bot_token": "1:x",
                  "home_channel_id": -1, "admin_user_id": 1, "role": "developer"},
        "adapter": {"type": "reasonix", "cwd": tmp, **adapter}})


class TestReasonixAdapter(unittest.TestCase):
    def test_default_command_is_a_headless_run_with_a_permission_mode(self):
        with TemporaryDirectory() as tmp:
            adapter = build_adapter(config(tmp))
            self.assertIsInstance(adapter, ReasonixAdapter)
            argv = adapter.build_argv("-rm everything? no: say hi")
        self.assertEqual(argv[:5], ["reasonix", "run", "-p", "--output-format", "text"])
        self.assertEqual(argv[argv.index("--permission-mode") + 1], "bypassPermissions")
        # The prompt follows '--', so a leading '-' is never read as a flag.
        self.assertEqual(argv[-2:], ["--", "-rm everything? no: say hi"])

    def test_permission_levels_and_model(self):
        expected = {"strict": "acceptEdits", "standard": "auto", "full": "bypassPermissions"}
        for level, mode in expected.items():
            with self.subTest(level=level), TemporaryDirectory() as tmp:
                argv = build_adapter(config(tmp, permissions=level,
                                            model="deepseek-pro")).build_argv("x")
                self.assertEqual(argv[argv.index("--permission-mode") + 1], mode)
                self.assertEqual(argv[argv.index("--model") + 1], "deepseek-pro")
        for ok in ("deepseek-pro", "deepseek-flash", "mimo-pro"):
            self.assertIsNone(model_problem("reasonix", ok), ok)
        for bad in ("two words", "opus", "gpt-5", "DeepSeek-Pro", "claude-opus-4-1"):
            self.assertIsNotNone(model_problem("reasonix", bad), bad)

    def test_a_topic_model_choice_reaches_the_argv(self):
        from swarmly.telegram.adapters.base import IncomingMessage
        calls = []

        class Done:
            returncode = 0

            async def communicate(self):
                return b"ok", b""

        async def runner(argv, cwd, env, timeout):
            calls.append(list(argv))
            return Done()

        import asyncio
        with TemporaryDirectory() as tmp:
            adapter = build_adapter(config(tmp, model="deepseek-flash"), runner=runner)
            asyncio.run(adapter.respond(IncomingMessage(text="hi", author_alias="a",
                                                        model="deepseek-pro")))
            asyncio.run(adapter.respond(IncomingMessage(text="hi", author_alias="a")))
        self.assertEqual(calls[0][calls[0].index("--model") + 1], "deepseek-pro")
        self.assertEqual(calls[1][calls[1].index("--model") + 1], "deepseek-flash")

    def test_a_topic_whose_folder_changed_starts_fresh(self):
        import asyncio
        from pathlib import Path
        from swarmly.telegram.adapters.base import AdapterSettings, IncomingMessage
        from swarmly.telegram.adapters.reasonix import ReasonixAdapter

        class Done:
            returncode = 0

            def __init__(self, out):
                self.out = out.encode()

            async def communicate(self):
                return self.out, b""

        with TemporaryDirectory() as root:
            one, two = Path(root) / "one", Path(root) / "two"
            one.mkdir()
            two.mkdir()
            state = Path(root) / "reasonix-sessions.json"
            calls = []
            outs = iter(['{"result": "one", "session_id": "sess-one"}',
                         '{"result": "two", "session_id": "sess-two"}'])

            async def runner(argv, cwd, env, timeout):
                calls.append(list(argv))
                return Done(next(outs))

            first = ReasonixAdapter("DeepSeek", AdapterSettings(
                type="reasonix", cwd=str(one)), runner=runner)
            first.use_state_file(state)
            message = IncomingMessage(text="hi", author_alias="admin", context_id="tg-9")
            self.assertEqual(asyncio.run(first.respond(message)).text, "one")
            second = ReasonixAdapter("DeepSeek", AdapterSettings(
                type="reasonix", cwd=str(two)), runner=runner)
            second.use_state_file(state)
            reply = asyncio.run(second.respond(message))
            self.assertEqual(reply.text, "two")
            self.assertNotIn("--resume", calls[1])
            self.assertEqual(second.session_for("tg-9"), "sess-two")

    def test_allow_commands_changes_nothing(self):
        with TemporaryDirectory() as tmp:
            plain = build_adapter(config(tmp)).build_argv("x")
            extra = build_adapter(config(tmp, allow_commands=["make"])).build_argv("x")
        self.assertEqual(plain, extra)

    def test_a_lost_session_quoted_on_stdout_does_not_reset_reasonix(self):
        import asyncio
        from pathlib import Path
        from swarmly.telegram.adapters.base import IncomingMessage, AdapterSettings
        from swarmly.telegram.adapters.reasonix import ReasonixAdapter

        class Done:
            def __init__(self, returncode, out, err):
                self.returncode, self.out, self.err = returncode, out.encode(), err.encode()

            async def communicate(self):
                return self.out, self.err

        with TemporaryDirectory() as tmp:
            calls = []
            outputs = iter([
                Done(0, '{"result": "one", "session_id": "sess-old"}', ""),
                Done(1, 'assistant says: no session matches "sess-old"\n', ""),
                Done(0, '{"result": "fresh", "session_id": "sess-new"}', ""),
            ])

            async def runner(argv, cwd, env, timeout):
                calls.append(list(argv))
                return next(outputs)

            adapter = ReasonixAdapter("DeepSeek", AdapterSettings(
                type="reasonix", cwd=tmp), runner=runner)
            adapter.use_state_file(Path(tmp) / "reasonix-sessions.json")
            message = IncomingMessage(text="hi", author_alias="admin", context_id="tg-9")
            self.assertEqual(asyncio.run(adapter.respond(message)).text, "one")
            reply = asyncio.run(adapter.respond(message))
            self.assertFalse(reply.ok)
            self.assertEqual(len(calls), 2, "stdout text triggered a fresh-session retry")
            self.assertEqual(adapter.session_for("tg-9"), "sess-old")

    def test_the_prompt_carries_the_channel_rules_and_the_role(self):
        from swarmly.telegram.adapters.base import IncomingMessage
        with TemporaryDirectory() as tmp:
            adapter = build_adapter(config(tmp))
            prompt = adapter.build_prompt(IncomingMessage(
                message_id=1, author_alias="Efty", text="add a test"))
        self.assertIn("add a test", prompt)
        self.assertIn("YOUR ROLE IN THE SWARM: developer", prompt)


if __name__ == "__main__":
    unittest.main()
