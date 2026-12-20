"""#838: role short forms and close-match suggestions for /project assign and /role."""

from __future__ import annotations

import tempfile
import unittest

from swarmly.telegram import role_rules
from tests.aio import run
from tests.test_membership import config_at, joined
from tests.test_project_roles import ProjectCommandCase
from tests.test_telegram_channel import ADMIN_ID, event, make_channel


class TestRoleNormalizationShortForms(unittest.TestCase):
    def test_short_forms_and_case_are_canonicalized(self):
        self.assertEqual(role_rules.normalize_roles(["QA", "Security"]),
                         ["qa-tester", "security-reviewer"])
        self.assertEqual(role_rules.normalize_roles(["Developer,QA"]),
                         ["developer", "qa-tester"])
        self.assertEqual(role_rules.normalize_roles(["SECURITY-REVIEWER"]),
                         ["security-reviewer"])
        self.assertEqual(role_rules.normalize_roles(["coordinator", "Developer"]),
                         ["coordinator", "developer"])

    def test_unknown_role_suggests_a_close_match(self):
        with self.assertRaises(role_rules.UnknownRole) as caught:
            role_rules.normalize_roles(["qa-testr"])
        self.assertEqual(str(caught.exception), "qa-testr")
        line = role_rules.unknown_role_line("qa-testr")
        self.assertIn("Unknown role 'qa-testr'", line)
        self.assertIn("did you mean qa-tester?", line.lower())
        no_match = role_rules.unknown_role_line("wizard")
        self.assertIn("Unknown role 'wizard'", no_match)
        self.assertNotIn("did you mean", no_match.lower())


class TestProjectAssignShortRoleForms(ProjectCommandCase):
    def test_project_assign_accepts_qa_and_security_short_forms(self):
        self.add()
        self.assertIn("Assigned", self.say("/project assign app Claudebot coordinator"))
        self.assertIn("Assigned", self.say("/project assign app Codex QA"))
        self.assertEqual(self.members()["Codex"], {"roles": ["qa-tester"]})
        self.assertIn("Assigned", self.say("/project assign app Reasonix security"))
        self.assertEqual(self.members()["Reasonix"], {"roles": ["security-reviewer"]})

    def test_project_assign_close_role_typo_suggests_the_real_role(self):
        from swarmly.telegram.commands import is_command_reply
        self.add()
        reply = self.say("/project assign app Codex qa-testr")
        self.assertIn("Unknown role 'qa-testr'", reply)
        self.assertIn("did you mean qa-tester?", reply.lower())
        self.assertTrue(is_command_reply(reply), reply)
        self.assertEqual(self.members(), {})


class TestGlobalRoleShortForms(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)

    def channel(self):
        return joined(make_channel(config_at(self.folder.name,
                                            peers={"Codex": "codex_x_bot"})),
                      role="coordinator")

    @staticmethod
    def say(channel, text, author_id=ADMIN_ID):
        before = len(channel._test_sender.sent)
        run(channel.handle_event(event(text, author_id=author_id, is_bot=False,
                                       username="alice")))
        return channel._test_sender.last if len(channel._test_sender.sent) > before else ""

    def test_role_accepts_qa_and_security_short_forms(self):
        channel = self.channel()
        self.say(channel, "/role @codex_x_bot QA")
        self.assertEqual(channel.config.peer_roles["Codex"], "qa-tester")
        self.say(channel, "/role @codex_x_bot Security")
        self.assertEqual(channel.config.peer_roles["Codex"], "security-reviewer")

    def test_role_close_typo_gets_did_you_mean(self):
        channel = self.channel()
        answer = self.say(channel, "/role @codex_x_bot qa-testr")
        self.assertIn("There is no role qa-testr", answer)
        self.assertIn("did you mean qa-tester?", answer.lower())
        self.assertFalse(channel.config.peer_roles.get("Codex"))


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
