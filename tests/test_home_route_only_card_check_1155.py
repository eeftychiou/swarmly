"""#1155: home opens topics only with ROUTE, and tapped cards check for existing topics."""

import dataclasses
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from swarmly.state import keys as K
from swarmly.state.store import MemoryLog, MemoryStore
from swarmly.telegram import home_coordinator as hc
from swarmly.telegram import topic_cards as cards_mod
from tests.test_telegram_channel import ADMIN_ID, GROUP, event, make_channel, make_config, run

HOME_TOPIC = 900
WORK_TOPIC = 307


def _make_home_channel(tmp: str):
    config = make_config(
        agent={"alias": "Claude", "name": "ClaudeBot", "role": "coordinator"},
        projects={
            "alpha": {
                "repo": "eeftychiou/swarmly",
                "topics": [HOME_TOPIC, WORK_TOPIC],
                "cwd": tmp,
                "enabled": True,
                "members": {
                    "Claude": {"roles": ["coordinator"]},
                    "Antigravity": {"roles": ["developer"]},
                },
            }
        },
    )
    config.source_path = Path(tmp) / "config.yaml"
    config.state.dir = tmp
    channel = make_channel(config)
    if getattr(channel, "router", None) is not None:
        channel.router._projects = [
            dataclasses.replace(proj, home_topic=HOME_TOPIC, home_coordination=True)
            for proj in channel.router._projects
        ]
    merged = channel.effective_projects
    channel.effective_projects = lambda: {
        key: dataclasses.replace(proj, home_topic=HOME_TOPIC, home_coordination=True)
        for key, proj in merged().items()
    }
    channel.bot = object()
    channel.routing_coordinator = lambda chat_id, thread_id: "Claude"
    channel.topics.remember(GROUP, WORK_TOPIC, "Fix #623", current=True)
    return channel


class TestHomeRouteOnlyCardCheck(unittest.TestCase):

    def test_new_topic_in_home_never_posts_card(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel = _make_home_channel(tmp)
            routed = []

            async def fake_route_reply(ev, text):
                routed.append(text)
                return 1

            channel._process_route_reply_text = fake_route_reply
            ev_home = event(
                "NEW_TOPIC: #623 Fix",
                author_id=202,
                username="ClaudeBot",
                thread_id=HOME_TOPIC,
                message_id=401,
            )
            run(channel._suggest_topic(ev_home, "#623 Fix", "Brief"))
            self.assertEqual(channel._topic_cards, {})
            self.assertEqual(len(routed), 1)
            self.assertIn("ROUTE: #623 new", routed[0])

            # Without an item ref, home gets ROUTE advice and no card is created.
            ev_no_item = event(
                "NEW_TOPIC: General cleanup",
                author_id=202,
                username="ClaudeBot",
                thread_id=HOME_TOPIC,
                message_id=402,
            )
            run(channel._suggest_topic(ev_no_item, "General cleanup", "Brief"))
            self.assertEqual(channel._topic_cards, {})
            self.assertTrue(
                any("ROUTE:" in str(msg) for msg in channel._test_sender.sent),
                channel._test_sender.sent,
            )

    def test_tapped_suggestion_and_choice_cards_check_existing_topic(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel = _make_home_channel(tmp)
            opened_calls = []

            async def fake_open_topic(*args, **kwargs):
                opened_calls.append((args, kwargs))

            channel._open_topic = fake_open_topic
            channel._linked_topic = lambda about, repo=None: (
                (GROUP, WORK_TOPIC) if "623" in str(about) else None
            )
            channel._topic_is_closed_or_gone = lambda chat_id, thread_id: False

            for kind in (cards_mod.SUGGESTION, cards_mod.CHOICE):
                card = cards_mod.Card(
                    id=f"card-{kind}",
                    kind=kind,
                    chat_id=GROUP,
                    thread_id=HOME_TOPIC,
                    message_id=501,
                    title="#623 Fix",
                    brief="Fix #623",
                    project="alpha",
                )
                channel._topic_cards[card.id] = card
                answer = run(channel._open_suggestion_card(card, ADMIN_ID))
                self.assertEqual(opened_calls, [])
                self.assertIn("already worked in", answer.lower())
                self.assertIn("t.me/", answer)
                self.assertEqual(card.state, cards_mod.HANDLED)

    def test_route_requests_tick_skips_pending_card_or_open_topic(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel = _make_home_channel(tmp)
            store = MemoryStore("Claude", MemoryLog())
            run(store.start())
            run(store.claim_lease(60.0))
            channel.state_link.store = store
            channel._message_store = lambda: store
            now = 10_000.0
            repo = "eeftychiou/swarmly"
            run(store.write(K.waiting(repo, 623), {"number": 623, "title": "Fix #623"}))
            run(store.write(
                K.route(repo, 623),
                {
                    "id": "req-623",
                    "repo": repo,
                    "number": 623,
                    "project": "alpha",
                    "home_chat": GROUP,
                    "home_thread": HOME_TOPIC,
                    "requested_at": now - hc.ROUTE_QUIET_SECONDS - 10,
                },
            ))

            turns = []

            async def fake_turn(prompt, chat_id, thread_id, **kwargs):
                turns.append(prompt)
                return SimpleNamespace(ok=True)

            channel.run_transport_turn = fake_turn
            channel._route_prompt = lambda project, req, waiting: _async_val("route prompt")

            # Case A: pending topic card exists for #623.
            card = cards_mod.Card(
                id="card-623",
                kind=cards_mod.SUGGESTION,
                chat_id=GROUP,
                thread_id=HOME_TOPIC,
                title="#623 Fix",
                project="alpha",
                repo=repo,
            )
            channel._topic_cards[card.id] = card
            self.assertEqual(run(channel._route_requests_tick(now=now)), 0)
            self.assertEqual(turns, [])

            # Case B: no pending card, but #623 already has an open work topic.
            channel._topic_cards.clear()
            channel._linked_topic = lambda about, repo=None: (GROUP, WORK_TOPIC)
            channel._topic_is_closed_or_gone = lambda chat_id, thread_id: False
            self.assertEqual(run(channel._route_requests_tick(now=now)), 0)
            self.assertEqual(turns, [])

            # Positive control: neither pending card nor open topic -> asks home.
            channel._linked_topic = lambda about, repo=None: None
            self.assertEqual(run(channel._route_requests_tick(now=now)), 1)
            self.assertEqual(len(turns), 1)


async def _async_val(val):
    return val
