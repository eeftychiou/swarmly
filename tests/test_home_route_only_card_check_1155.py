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

            # Multi-item title emits one ROUTE line per ref in title.
            routed.clear()
            ev_multi = event(
                "NEW_TOPIC: #623 and #626 Fix",
                author_id=202,
                username="ClaudeBot",
                thread_id=HOME_TOPIC,
                message_id=403,
            )
            run(channel._suggest_topic(ev_multi, "#623 and #626 Fix", "Brief"))
            self.assertEqual(channel._topic_cards, {})
            self.assertEqual(len(routed), 1)
            self.assertIn("ROUTE: #623 new — #623 and #626 Fix", routed[0])
            self.assertIn("ROUTE: #626 new — #623 and #626 Fix", routed[0])

            # Ref only in brief is ignored (#948); sends ROUTE advice and creates no card.
            channel._test_sender.sent.clear()
            routed.clear()
            ev_brief_only = event(
                "NEW_TOPIC: General cleanup",
                author_id=202,
                username="ClaudeBot",
                thread_id=HOME_TOPIC,
                message_id=404,
            )
            run(channel._suggest_topic(ev_brief_only, "General cleanup", "See #999"))
            self.assertEqual(routed, [])
            self.assertEqual(channel._topic_cards, {})
            self.assertTrue(
                any("ROUTE:" in str(msg) for msg in channel._test_sender.sent),
                channel._test_sender.sent,
            )

            # Refused route line does not emit a second generic ROUTE advice notice.
            channel._test_sender.sent.clear()

            async def fake_route_refused(ev, text):
                return 0

            channel._process_route_reply_text = fake_route_refused
            run(channel._suggest_topic(ev_home, "#623 Fix", "Brief"))
            self.assertEqual(channel._test_sender.sent, [])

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

    def test_recover_waiting_issues_holds_deadline_for_open_topic_and_pending_card(self):
        with tempfile.TemporaryDirectory() as tmp:
            from swarmly.state import approvals as approvals_mod

            channel = _make_home_channel(tmp)
            store = MemoryStore("Claude", MemoryLog())
            run(store.start())
            run(store.claim_lease(60.0))
            channel.state_link.store = store
            channel._message_store = lambda: store
            now = 10_000.0
            repo = "eeftychiou/swarmly"
            run(approvals_mod.record_approval(
                store, repo, 623, by="admin:1", source="admin-message"
            ))
            run(store.write(K.waiting(repo, 623), {
                "number": 623,
                "title": "Fix #623",
                "ref": f"https://github.com/{repo}/issues/623",
                "kind": "issue",
                "project": "alpha",
                "by": "admin:1",
            }))
            run(store.write(K.route(repo, 623), {
                "id": "req-623",
                "repo": repo,
                "number": 623,
                "project": "alpha",
                "home_chat": GROUP,
                "home_thread": HOME_TOPIC,
                "requested_at": now - hc.ROUTE_TIMEOUT_SECONDS - 60,
                "deadline": now - 10,
            }))

            opened = []

            async def fake_open(*args, **kwargs):
                opened.append((args, kwargs))
                return True, "ok", 999, "new"

            channel._open_issue_topic = fake_open
            channel._item_placed_in_topic = lambda *a, **kw: _async_val(False)
            channel._tracking_approval = lambda *a, **kw: _async_val((None, ""))
            channel._dependency_open_kwargs = lambda *a, **kw: _async_val({})
            channel._home_location = lambda proj: (GROUP, HOME_TOPIC)
            channel._message_clock = lambda: now
            channel._home_coord_holder_ready = lambda: True

            # B1: open work topic holds the deadline fallback (no new/moved topic).
            channel.state_link.open_work_topic = lambda ref: WORK_TOPIC
            run(channel._recover_waiting_issues())
            self.assertEqual(opened, [])

            # S1: pending topic card holds the deadline fallback.
            channel.state_link.open_work_topic = lambda ref: None
            channel._linked_topic = lambda about, repo=None: None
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
            run(channel._recover_waiting_issues())
            self.assertEqual(opened, [])

            # Positive control: with neither open topic nor pending card, deadline opens.
            channel._topic_cards.clear()
            run(channel._recover_waiting_issues())
            self.assertEqual(len(opened), 1)


async def _async_val(val):
    return val
