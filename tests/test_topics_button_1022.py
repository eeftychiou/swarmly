"""Acceptance tests for #1022 (slice 4 of #1018): the home topic's Topics button.

A pinned Topics button lists a project's open topics with states, pages and a separate
archived view; the dashboard's project view shows the same states; archived and other-project
topics never appear; only the admin can change the message; a deleted pin is posted again.
"""

from __future__ import annotations

import asyncio
import time
import types
import unittest

from swarmly.state import keys as K
from swarmly.state.records import Link, Topic
from swarmly.telegram import topic_cards as cards_mod
from swarmly.telegram.owed import Row
from swarmly.telegram.projects import ProjectSettings, project_to_record
from tests.aio import run
from tests.test_home_coordinator_983 import (GROUP, HOME, REPO, TOPIC, HomeCase,
                                             TokenScripted)
from tests.test_telegram_channel import ADMIN_ID
from tests.test_topic_open import TopicBot

STAMP = "2026-12-25T00:00:00Z"


def iso(epoch: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch))


class BoardBot(TopicBot):
    """The topic bot plus the pin calls a pinned Topics button needs."""

    def __init__(self):
        super().__init__()
        self.pins = []
        self.edit_error: Exception | None = None
        self.edited: list = []

    async def send_message(self, **kwargs):
        reply = await super().send_message(**kwargs)
        row = dict(kwargs)
        row["message_id"] = reply.message_id
        self.sent[-1] = row
        return reply

    async def pin_chat_message(self, **kwargs):
        self.pins.append(dict(kwargs))
        return True

    async def edit_message_text(self, **kwargs):
        if self.edit_error is not None:
            raise self.edit_error
        self.edited.append(dict(kwargs))
        return await super().edit_message_text(**kwargs)


def buttons(markup):
    rows = markup["inline_keyboard"] if isinstance(markup, dict) else markup.inline_keyboard
    for row in rows:
        for button in row:
            if isinstance(button, dict):
                yield (button.get("text") or "", button.get("callback_data") or "",
                       button.get("url") or "")
            else:
                yield (getattr(button, "text", "") or "",
                       getattr(button, "callback_data", "") or "",
                       getattr(button, "url", "") or "")


def work(number, *, status="open", phase="development", at=STAMP):
    return Link(
        id=f"L{number}", provider="github", kind="issue",
        ref=f"https://github.com/{REPO}/issues/{number}", role="work",
        title=f"#{number} Issue {number}", status=status, phase=phase,
        phase_at=at, added_by="admin", added_at=at, updated_by="admin", updated_at=at,
    ).to_dict()


class TopicsButtonCase(HomeCase):
    async def _ready(self, home, topics=(), *, extra_project=False):
        home.bot = BoardBot()
        store = home.state_link.store
        await store.claim_lease(10 ** 6)
        await self.seed_project(store)
        rec = dict(store.read(K.project("app")) or {})
        pairs = list(rec.get("topics") or [])
        for entry in topics:
            tid = int(entry["topic_id"])
            if tid not in pairs:
                pairs.append(tid)
        rec["topics"] = pairs
        await store.write(K.project("app"), rec)
        if extra_project:
            other = ProjectSettings(
                key="other", repo="org/other", cwd=self._ws.name,
                topics=[(None, 900)], members={"Hermes": {"roles": ["coordinator"]}})
            await store.write(K.project("other"), project_to_record(
                other, updated_by="admin", updated_at=STAMP, home_chat_id=GROUP))
        now = self.clock()
        for entry in topics:
            tid = int(entry["topic_id"])
            title = str(entry.get("title") or f"Topic {tid}")
            topic = Topic(
                topic_id=tid, chat_id=GROUP, title=title,
                status=str(entry.get("status") or "open"),
                opened_by="admin", opened_at=STAMP,
                last_activity=iso(entry.get("last_activity", now - 60)),
                links=list(entry.get("links") or []),
                archived=bool(entry.get("archived", False)),
            )
            await store.write(K.topic(tid), topic.to_dict())
            home.topics.remember(GROUP, tid, title)
        await store.refresh()
        home._rebuild_router()
        return store

    async def _board(self, home, *, thread_id=HOME):
        """The latest sent message that carries the Topics button."""
        for message in reversed(home.bot.sent):
            if message.get("message_thread_id") == thread_id:
                for label, data, _url in buttons(message.get("reply_markup") or {}):
                    if "topics" in str(label).lower() and data:
                        return message
        return None

    async def _boards(self, home, *, thread_id=HOME):
        for message in reversed(home.bot.sent):
            if message.get("message_thread_id") == thread_id:
                return message
        return None

    async def _press(self, home, data, user=ADMIN_ID):
        answers = []

        async def answer(text=""):
            answers.append(text)

        await home._on_aiogram_callback(types.SimpleNamespace(
            data=data, from_user=types.SimpleNamespace(id=user), answer=answer))
        await self.drain(home)
        return answers

    def _admin(self, text, *, thread_id=HOME, message_id=1):
        return self.event(text, author_id=ADMIN_ID, username="admin", is_bot=False,
                          thread_id=thread_id, message_id=message_id)

    def event(self, *args, **kwargs):
        from tests.test_telegram_channel import event
        return event(*args, **kwargs)


class TopicsButtonCreationTests(TopicsButtonCase):
    def test_project_home_posts_and_pins_a_topics_button(self):
        self.topic_members[(None, TOPIC)] = {
            "Hermes": {"roles": ["coordinator"]},
            "Codex": {"roles": ["developer"]},
        }
        home = self.make_channel("Hermes", adapter=TokenScripted())
        self.start(home)

        async def go():
            store = await self._ready(home, [
                ({"topic_id": HOME, "title": "Home"}),
                ({"topic_id": TOPIC, "title": "Login fixes",
                  "links": [work(12)]}),
            ])
            # Make TOPIC the home topic through the command itself.
            rec = dict(store.read(K.project("app")) or {})
            rec["home_topic"] = None
            await store.write(K.project("app"), rec)
            await store.refresh()
            home._rebuild_router()
            await home.handle_event(self._admin("/project home app", thread_id=TOPIC,
                                               message_id=10))
            await self.drain(home)
            self.assertEqual(rec.get("home_topic"), None)
            board = await self._board(home, thread_id=TOPIC)
            self.assertIsNotNone(board, f"no Topics button posted: {home.bot.sent}")
            self.assertEqual(home.bot.sent[-1].get("chat_id"), GROUP)
            self.assertTrue(home.bot.pins, "the Topics button was not pinned")
            self.assertEqual(home.bot.pins[-1].get("chat_id"), GROUP)

        run(go())

    def test_existing_home_topic_gets_the_button_on_the_next_beat(self):
        home = self.make_channel("Hermes", adapter=TokenScripted())
        self.start(home)

        async def go():
            await self._ready(home, [
                ({"topic_id": HOME, "title": "Home"}),
                ({"topic_id": TOPIC, "title": "Login fixes", "links": [work(12)]}),
            ])
            await home.state_link.beat(now=self.clock())
            await self.drain(home)
            board = await self._board(home, thread_id=HOME)
            self.assertIsNotNone(board, "an existing home topic got no Topics button")
            self.assertTrue(home.bot.pins, "the existing home topic button was not pinned")

        run(go())


class TopicsCoordinatorTests(TopicsButtonCase):
    def test_only_the_home_topic_coordinator_posts_and_handles_the_button(self):
        # Hermes is the swarm coordinator and lease holder, but the home topic's roster
        # names Codex as its coordinator: only Codex may own the pinned Topics button.
        home = self.make_channel("Hermes", adapter=TokenScripted())
        codex = self.make_channel("Codex", adapter=TokenScripted())
        self.start(home, codex)

        async def go():
            store = home.state_link.store
            await store.claim_lease(10 ** 6)
            await self.seed_project(store)
            rec = dict(store.read(K.project("app")) or {})
            mapping = dict(rec.get("topic_members") or {})
            mapping[str(HOME)] = {
                "Hermes": {"roles": ["developer"]},
                "Codex": {"roles": ["coordinator"]},
            }
            rec["topic_members"] = mapping
            await store.write(K.project("app"), rec)
            now = self.clock()
            topics = (
                (HOME, "Home", now),
                (TOPIC, "Login fixes", now - 60),
            )
            for tid, title, stamp in topics:
                await store.write(K.topic(tid), Topic(
                    topic_id=tid, chat_id=GROUP, title=title, status="open",
                    opened_by="admin", opened_at=STAMP,
                    last_activity=iso(stamp),
                    links=([work(12)] if tid == TOPIC else []),
                ).to_dict())
            await store.refresh()
            for ch in (home, codex):
                ch.bot = BoardBot()
                await ch.state_link.store.refresh()
                ch._rebuild_router()
                for tid, title, _stamp in topics:
                    ch.topics.remember(GROUP, tid, title)
            self.assertEqual(home.routing_coordinator(GROUP, HOME), "Codex")
            self.assertTrue(home.is_coordinator())
            self.assertTrue(home._answers_for_swarm())
            # The swarm coordinator's beat must not post or pin its own button.
            await home.state_link.beat(now=now)
            await self.drain(home)
            self.assertEqual(
                [m for m in home.bot.sent if m.get("message_thread_id") == HOME], [],
                "the non-home coordinator posted a Topics button")
            self.assertEqual(home.bot.pins, [],
                             "the non-home coordinator pinned a Topics button")
            # The home-topic coordinator's beat posts and pins the one button.
            await codex.state_link.beat(now=now)
            await self.drain(codex)
            board = await self._board(codex, thread_id=HOME)
            self.assertIsNotNone(board, "the home-topic coordinator posted no Topics button")
            self.assertTrue(codex.bot.pins)
            data = next(data for label, data, _ in buttons(board["reply_markup"])
                        if "topics" in str(label).lower())
            # A tap on a non-owner bot changes nothing.
            before_sent, before_edits = len(home.bot.sent), len(codex.bot.edited)
            answers = await self._press(home, data)
            self.assertEqual(len(home.bot.sent), before_sent)
            self.assertEqual(len(codex.bot.edited), before_edits)
            self.assertTrue(answers and "does not manage" in answers[-1].lower(), answers)
            # The home-topic coordinator edits its own pinned message in place.
            await self._press(codex, data)
            self.assertEqual(codex.bot.edited[-1].get("message_id"),
                             board.get("message_id"))
            self.assertIn("Login fixes",
                          str(codex.bot.edited[-1].get("text") or ""))

        run(go())


    def test_empty_routing_allows_only_the_swarm_coordinator(self):
        # No roster coordinator for home and no live project lease: routing_coordinator() is
        # "", so the button must still have one explicit owner (the swarm coordinator / lease
        # holder), never every Topics-capable bot.
        home = self.make_channel("Hermes", adapter=TokenScripted())
        codex = self.make_channel("Codex", adapter=TokenScripted())
        self.start(home, codex)

        async def go():
            store = home.state_link.store
            await store.claim_lease(10 ** 6)
            await self.seed_project(store)
            rec = dict(store.read(K.project("app")) or {})
            mapping = dict(rec.get("topic_members") or {})
            mapping[str(HOME)] = {
                "Hermes": {"roles": ["developer"]},
                "Codex": {"roles": ["developer"]},
            }
            rec["topic_members"] = mapping
            await store.write(K.project("app"), rec)
            now = self.clock()
            for tid, title, stamp in (
                    (HOME, "Home", now), (TOPIC, "Login fixes", now - 60)):
                await store.write(K.topic(tid), Topic(
                    topic_id=tid, chat_id=GROUP, title=title, status="open",
                    opened_by="admin", opened_at=STAMP,
                    last_activity=iso(stamp),
                    links=([work(12)] if tid == TOPIC else []),
                ).to_dict())
            await store.refresh()
            for ch in (home, codex):
                ch.bot = BoardBot()
                await ch.state_link.store.refresh()
                ch._rebuild_router()
                for tid, title, _stamp in ((HOME, "Home", now),
                                           (TOPIC, "Login fixes", now)):
                    ch.topics.remember(GROUP, tid, title)
            self.assertEqual(home.routing_coordinator(GROUP, HOME), "")
            codex.is_coordinator = lambda *a, **k: False
            codex._answers_for_swarm = lambda: False
            self.assertTrue(home.is_coordinator())
            # The non-coordinator's beat posts and pins nothing.
            await codex.state_link.beat(now=now)
            await self.drain(codex)
            self.assertEqual(
                [m for m in codex.bot.sent if m.get("message_thread_id") == HOME], [],
                "a non-coordinator posted a Topics button on empty routing")
            self.assertEqual(codex.bot.pins, [],
                             "a non-coordinator pinned a Topics button on empty routing")
            # The swarm coordinator's beat owns the one button.
            await home.state_link.beat(now=now)
            await self.drain(home)
            board = await self._board(home, thread_id=HOME)
            self.assertIsNotNone(board, "the swarm coordinator posted no Topics button")
            self.assertTrue(home.bot.pins)
            data = next(data for label, data, _ in buttons(board["reply_markup"])
                        if "topics" in str(label).lower())
            before_sent, before_edits = len(codex.bot.sent), len(codex.bot.edited)
            answers = await self._press(codex, data)
            self.assertEqual(len(codex.bot.sent), before_sent)
            self.assertEqual(len(codex.bot.edited), before_edits)
            self.assertTrue(answers and "does not manage" in answers[-1].lower(), answers)
            await self._press(home, data)
            self.assertEqual(home.bot.edited[-1].get("message_id"),
                             board.get("message_id"))
            self.assertIn("Login fixes",
                          str(home.bot.edited[-1].get("text") or ""))

        run(go())


class TopicsListTests(TopicsButtonCase):
    def _topics(self):
        now = self.clock()
        return [
            {"topic_id": HOME, "title": "Home", "last_activity": now},
            {"topic_id": 81, "title": "Login fixes", "last_activity": now - 3600,
             "links": [work(12)]},
            {"topic_id": 82, "title": "Payments", "last_activity": now - 60,
             "links": [work(14)]},
            {"topic_id": 83, "title": "Docs", "last_activity": now - 120,
             "links": [work(15)]},
            {"topic_id": 84, "title": "Done thing", "last_activity": now - 180,
             "links": [work(16, status="closed", phase="done")]},
            {"topic_id": 85, "title": "Nothing", "last_activity": now - 240},
            {"topic_id": 86, "title": "Archived old", "last_activity": now - 3 * 86400,
             "archived": True, "links": [work(17, status="closed", phase="done")]},
        ]

    async def _open_list(self, home):
        store = await self._ready(home, self._topics(), extra_project=True)
        await store.write(K.topic(900), Topic(
            topic_id=900, chat_id=GROUP, title="Other project topic", status="open",
            opened_by="admin", opened_at=STAMP, last_activity=iso(self.clock()),
            links=[work(18)]).to_dict())
        rows = [
            Row(kind="admin", item="#12", debtor="admin", owes="an answer",
                topic="tg-81"),
            Row(kind="progress", item="#15", debtor="Codex", owes="a verdict",
                topic="tg-83"),
        ]
        await store.write(K.agent("Hermes", "owed"), {"rows": [r.to_dict() for r in rows]})
        await store.refresh()
        home._rebuild_router()
        # A turn lock held for topic 82 makes it "working".
        lock = asyncio.Lock()
        await lock.acquire()
        home._turn_locks[(GROUP, 82)] = lock
        await home.state_link.beat(now=self.clock())
        await self.drain(home)

        async def go():
            try:
                board = await self._board(home, thread_id=HOME)
                self.assertIsNotNone(board, "no Topics button on beat")
                data = next(data for label, data, _ in buttons(board["reply_markup"])
                            if "topics" in str(label).lower())
                sent_before = len(home.bot.sent)
                await self._press(home, data)
                self.assertEqual(len(home.bot.sent), sent_before,
                                 "pressing Topics sent a new message instead of editing")
                self.assertTrue(home.bot.edited,
                                "pressing Topics did not edit the pinned message")
                edited = home.bot.edited[-1]
                self.assertEqual(edited.get("message_id"), board.get("message_id"))
                return edited, home
            finally:
                home._turn_locks.pop((GROUP, 82), None)

        return await go()

    def test_list_shows_states_issues_activity_and_needs_you_first(self):
        home = self.make_channel("Hermes", adapter=TokenScripted())
        self.start(home)

        async def go():
            edited, _ = await self._open_list(home)
            text = str(edited.get("text") or "")
            labels = [label for label, _data, url in buttons(edited["reply_markup"])
                      if url]
            joined = "\n".join(labels)
            self.assertIn("needs you", joined.lower())
            self.assertIn("working", joined.lower())
            self.assertIn("waiting", joined.lower())
            self.assertIn("finished", joined.lower())
            self.assertIn("idle", joined.lower())
            self.assertIn("Login fixes", joined)
            self.assertIn("#12", joined)
            self.assertIn("ago", joined.lower())
            # Needs-you first, then most recently active.
            order = [title for title in ("Login fixes", "Payments", "Docs",
                                         "Done thing", "Nothing")
                     if title in joined]
            positions = [joined.index(title) for title in order]
            self.assertEqual(positions, sorted(positions), joined)
            self.assertIn("needs you", labels[0].lower())
            self.assertIn("Login fixes", labels[0])
            self.assertNotIn("Archived old", joined)
            self.assertNotIn("Other project topic", joined)
            self.assertIn("Archived (1)", text)
            # Every entry button opens its topic link.
            from swarmly.telegram.topic_open import topic_link
            self.assertIn(topic_link(GROUP, 81),
                          [url for _l, _d, url in buttons(edited["reply_markup"])])
            # A second tap refreshes the same message.
            data = next(data for label, data, _ in buttons(edited["reply_markup"])
                        if "topics" in str(label).lower())
            before_edits = len(home.bot.edited)
            sent_before = len(home.bot.sent)
            await self._press(home, data)
            self.assertEqual(len(home.bot.edited), before_edits + 1)
            self.assertEqual(home.bot.edited[-1].get("message_id"),
                             edited.get("message_id"))
            self.assertEqual(len(home.bot.sent), sent_before)

        run(go())

    def test_archived_button_opens_separate_archived_view(self):
        home = self.make_channel("Hermes", adapter=TokenScripted())
        self.start(home)

        async def go():
            edited, _ = await self._open_list(home)
            data = next(data for label, data, _ in buttons(edited["reply_markup"])
                        if str(label).startswith("Archived"))
            await self._press(home, data)
            archived = home.bot.edited[-1]
            text = str(archived.get("text") or "")
            self.assertIn("Archived old", text)
            self.assertNotIn("Login fixes", text)
            self.assertNotIn("Other project topic", text)
            # Back to the open list.
            back = next(data for label, data, _ in buttons(archived["reply_markup"])
                        if "topics" in str(label).lower())
            await self._press(home, back)
            self.assertIn("Login fixes", str(home.bot.edited[-1].get("text") or ""))

        run(go())

    def test_sixty_topics_are_paged_and_all_reachable(self):
        home = self.make_channel("Hermes", adapter=TokenScripted())
        self.start(home)

        async def go():
            now = self.clock()
            topics = [{"topic_id": HOME, "title": "Home", "last_activity": now}]
            topics += [{"topic_id": 200 + i, "title": f"Topic {i}",
                        "last_activity": now - i * 60} for i in range(60)]
            store = await self._ready(home, topics)
            await store.refresh()
            await home.state_link.beat(now=now)
            await self.drain(home)
            board = await self._board(home, thread_id=HOME)
            self.assertIsNotNone(board)
            data = next(data for label, data, _ in buttons(board["reply_markup"])
                        if "topics" in str(label).lower())
            await self._press(home, data)
            seen = []
            page_ids = set()
            for _ in range(40):
                edited = home.bot.edited[-1]
                page_ids.add(edited.get("message_id"))
                for _label, _data, url in buttons(edited["reply_markup"]):
                    if url and url not in seen:
                        seen.append(url)
                next_data = next((data for label, data, url in
                                  buttons(edited["reply_markup"])
                                  if "next" in str(label).lower() and url == ""), None)
                if next_data is None:
                    break
                await self._press(home, next_data)
            self.assertEqual(len(seen), 60, f"paged through {len(seen)} of 60 topics")
            self.assertEqual(len(set(seen)), 60)
            self.assertEqual(len(page_ids), 1, "paging sent a new message")
            self.assertLessEqual(len(list(buttons(home.bot.edited[-1]["reply_markup"]))), 12)

        run(go())

    def test_only_admin_taps_change_the_message_and_deleted_pin_is_reposted(self):
        home = self.make_channel("Hermes", adapter=TokenScripted())
        self.start(home)

        async def go():
            await self._ready(home, [
                {"topic_id": HOME, "title": "Home", "last_activity": self.clock()},
                {"topic_id": TOPIC, "title": "Login fixes", "links": [work(12)]},
            ])
            await home.state_link.beat(now=self.clock())
            await self.drain(home)
            board = await self._board(home, thread_id=HOME)
            self.assertIsNotNone(board)
            data = next(data for label, data, _ in buttons(board["reply_markup"])
                        if "topics" in str(label).lower())
            before = len(home.bot.edited)
            answers = await self._press(home, data, user=999)
            self.assertEqual(len(home.bot.edited), before,
                             "a non-admin tap changed the Topics message")
            self.assertTrue(answers and "admin" in answers[-1].lower(), answers)
            # Delete the pinned message: the next beat posts and pins it again.
            old_id = board.get("message_id")
            home.bot.edit_error = RuntimeError("Bad Request: message to edit not found")
            before_sent = len(home.bot.sent)
            await home.state_link.beat(now=self.clock() + 1)
            await self.drain(home)
            self.assertEqual(len(home.bot.sent), before_sent + 1,
                             "a deleted pinned message was not posted again")
            home.bot.edit_error = None
            new_board = await self._board(home, thread_id=HOME)
            self.assertNotEqual(new_board.get("message_id"), old_id)
            self.assertTrue(home.bot.pins)
            new_data = next(data for label, data, _ in buttons(new_board["reply_markup"])
                            if "topics" in str(label).lower())
            await self._press(home, new_data)
            self.assertEqual(home.bot.edited[-1].get("message_id"),
                             new_board.get("message_id"))

        run(go())


class DashboardStatesTests(TopicsButtonCase):
    def test_dashboard_project_view_has_same_states_and_no_archived(self):
        home = self.make_channel("Hermes", adapter=TokenScripted())
        self.start(home)

        async def go():
            now = self.clock()
            topics = [
                {"topic_id": HOME, "title": "Home", "last_activity": now},
                {"topic_id": 81, "title": "Login fixes", "last_activity": now - 3600,
                 "links": [work(12)]},
                {"topic_id": 82, "title": "Done thing", "last_activity": now - 180,
                 "links": [work(16, status="closed", phase="done")]},
                {"topic_id": 86, "title": "Archived old", "last_activity": now - 3 * 86400,
                 "archived": True},
            ]
            store = await self._ready(home, topics)
            row = Row(kind="admin", item="#12", debtor="admin", owes="an answer",
                      topic="tg-81")
            await store.write(K.agent("Hermes", "owed"), {"rows": [row.to_dict()]})
            await store.refresh()
            state = home.web_state(now=now)
            groups = {g["key"]: g for g in state["registry"]["projects"]}
            cards = {c["topic"]: c for c in groups["app"]["topics"]}
            self.assertIn("Login fixes", cards)
            self.assertIn("Done thing", cards)
            self.assertEqual(cards["Login fixes"].get("state"), "needs you")
            self.assertEqual(cards["Done thing"].get("state"), "finished")
            self.assertIn("#12", cards["Login fixes"].get("open_issues", []))
            self.assertNotIn("Archived old", cards)
            # The admin inbox sees the same admin-owed row.
            owed_ids = [row.get("item") for row in
                        (state["inbox"].get("admin_owed") or [])]
            self.assertIn("#12", owed_ids)

        run(go())

    def test_desk_dashboard_marks_card_topics_as_needs_you(self):
        from swarmly.state.telegram_store import TelegramStore
        from swarmly.telegram.desk.state import DeskState
        from tests.test_desk_state import desk_config
        from tests.test_state_store import FakeIO

        home = self.make_channel("Hermes", adapter=TokenScripted())
        self.start(home)

        async def go():
            now = self.clock()
            topics = [
                {"topic_id": HOME, "title": "Home", "last_activity": now},
                {"topic_id": 81, "title": "Login fixes", "last_activity": now - 3600,
                 "links": [work(12)]},
            ]
            desk_store = TelegramStore("desk", FakeIO(self.group, "desk"),
                                       clock=self.clock)
            self.group.stores["desk"] = desk_store
            await desk_store.start()
            desk = DeskState(desk_config(self._tmp.name), clock=self.clock,
                             store=desk_store)
            await desk.start()
            store = await self._ready(home, topics)
            card = cards_mod.Card(
                id="card-81", kind=cards_mod.APPROVAL, chat_id=GROUP, thread_id=81,
                message_id=501, title="Approve #12", state=cards_mod.OPEN)
            home._topic_cards[card.id] = card
            await home.state_link.beat(now=now)
            await self.drain(home)
            self.assertEqual(home._topics_admin_needed(now=now), {81})
            key = K.agent("Hermes", "admin-needed")
            self.assertEqual(store.read(key), {"topics": [81]})
            version = store.version(key)
            # An unchanged set is not rewritten on the next beat.
            await home.state_link.beat(now=now)
            await self.drain(home)
            self.assertEqual(store.version(key), version)
            await desk_store.refresh()
            view = desk.registry(now=now, projects=home.web_projects())
            groups = {g["key"]: g for g in view["projects"]}
            cards = {c["topic"]: c for c in groups["app"]["topics"]}
            self.assertIn("Login fixes", cards, view)
            self.assertEqual(cards["Login fixes"].get("state"), "needs you")
            # Closing the card clears the published set and the desk state follows.
            card.state = cards_mod.HANDLED
            await home.state_link.beat(now=now + 1)
            await self.drain(home)
            self.assertEqual(home._topics_admin_needed(now=now + 1), set())
            self.assertIsNone(store.read(key))
            version = store.version(key)
            await home.state_link.beat(now=now + 2)
            await self.drain(home)
            self.assertEqual(store.version(key), version)
            await desk_store.refresh()
            view = desk.registry(now=now + 1, projects=home.web_projects())
            groups = {g["key"]: g for g in view["projects"]}
            cards = {c["topic"]: c for c in groups["app"]["topics"]}
            self.assertIn("Login fixes", cards, view)
            self.assertEqual(cards["Login fixes"].get("state"), "idle")

        run(go())


if __name__ == "__main__":
    unittest.main()
