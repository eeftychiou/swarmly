"""#1157: no hand-offs, reminders or 'took no turn' notices in a home topic."""

import dataclasses
import tempfile
import unittest
from pathlib import Path

from swarmly.telegram import home_coordinator as hc
from tests.test_telegram_channel import GROUP, event, make_channel, make_config, run

HOME_TOPIC = 900
WORK_TOPIC = 307


def _make_home_channel(tmp: str):
    config = make_config(
        agent={"alias": "DeepSeek", "name": "DeepSeekBot", "role": "developer"},
        projects={
            "alpha": {
                "repo": "eeftychiou/swarmly",
                "topics": [HOME_TOPIC, WORK_TOPIC],
                "cwd": tmp,
                "enabled": True,
                "members": {
                    "Claude": {"roles": ["coordinator"]},
                    "DeepSeek": {"roles": ["developer"]},
                    "Codex": {"roles": ["developer"]},
                },
            }
        },
    )
    config.source_path = Path(tmp) / "config.yaml"
    config.state.dir = tmp
    channel = make_channel(config)
    channel.router = None
    merged = channel.effective_projects
    channel.effective_projects = lambda: {
        key: dataclasses.replace(proj, home_topic=HOME_TOPIC)
        for key, proj in merged().items()
    }
    channel.bot = object()
    channel._start = channel._clock()
    return channel


class TestHomeNoHandoffsNotices(unittest.TestCase):

    def test_no_took_no_turn_notice_in_home_topic(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel = _make_home_channel(tmp)
            self.assertTrue(channel._is_home_topic(GROUP, HOME_TOPIC))
            self.assertFalse(channel._is_home_topic(GROUP, WORK_TOPIC))

            ev_home = event(
                "ASSIGN: @DeepSeekBot please build #1155",
                author_id=202,
                username="ClaudeBot",
                thread_id=HOME_TOPIC,
                message_id=401,
            )
            run(channel._mention_drop_notice(
                ev_home, "the home topic runs only its home coordinator"
            ))
            run(channel._unlinked_notice(ev_home))
            self.assertEqual(channel._test_sender.sent, [])

            # Positive control: non-home work topic still posts the notice.
            ev_work = event(
                "ASSIGN: @DeepSeekBot please build #1155",
                author_id=202,
                username="ClaudeBot",
                thread_id=WORK_TOPIC,
                message_id=402,
            )
            run(channel._mention_drop_notice(
                ev_work, "only the coordinator runs here"
            ))
            self.assertEqual(len(channel._test_sender.sent), 1)
            self.assertIn("took no turn", str(channel._test_sender.sent[0]))

    def test_no_handoff_recorded_in_home_topic(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel = _make_home_channel(tmp)
            noted = []
            channel._note_owed_handoffs = lambda peers, chat_id, thread_id, items=None: noted.append(
                (list(peers), chat_id, thread_id)
            )

            channel._mirror_handoffs(
                "@CodexBot please build #1155", GROUP, HOME_TOPIC, 55
            )
            self.assertEqual(channel._pending_handoffs, {})
            self.assertEqual(noted, [])

            # Positive control: non-home work topic records the hand-off.
            channel._mirror_handoffs(
                "@CodexBot please build #1155", GROUP, WORK_TOPIC, 56
            )
            self.assertIn((GROUP, WORK_TOPIC, "Codex"), channel._pending_handoffs)
            self.assertEqual(len(noted), 1)

    def test_no_handoff_reminded_or_escalated_in_home_topic(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel = _make_home_channel(tmp)
            tasks = []
            channel._run_own_task = lambda text, chat, thread, name: tasks.append((text, thread))
            channel._pending_handoffs[(GROUP, HOME_TOPIC, "Codex")] = {
                "at": channel._start,
                "message_id": 55,
                "nudged": False,
                "item": "#1155",
            }

            channel._clock = lambda t=channel._start + 11 * 60: t
            run(channel.check_stalled_handoffs())
            channel._clock = lambda t=channel._start + 21 * 60: t
            run(channel.check_stalled_handoffs())

            self.assertEqual(channel._test_sender.sent, [])
            self.assertEqual(tasks, [])
            self.assertEqual(channel._pending_handoffs, {})

    def test_home_briefing_instructs_address_topic_coordinators(self):
        text = hc.render_home_briefing(
            role_text="Coordinator",
            rules="",
            memory="",
            table="",
            questions=[],
            recent=[],
        )
        lower = text.lower()
        self.assertIn("topic coordinator", lower)
        self.assertIn("assign:", lower)
        self.assertIn("not agents", lower)
