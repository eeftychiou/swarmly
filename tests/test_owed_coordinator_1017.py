"""#1017: the coordinator manages the owed list; the admin never has to send /owed close.

Acceptance tests for the coordinator's closing line, the admin-answer gate, topic/repo
scoping, the Admin inbox link, stale-row closure and the notices/role text.
"""

from __future__ import annotations

import datetime
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from swarmly.state import keys as K
from swarmly.telegram import owed as ow
from swarmly.telegram import owed_guard as guard
from swarmly.telegram.adapters.base import AdapterReply
from tests.test_telegram_channel import ADMIN_ID, GROUP, event, make_channel, make_config, run

REPO = "owner/app"
OTHER = "owner/presshub"
NOW = 2_000_000_000.0


def iso(epoch):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch))


def progress(item="#513", debtor="Reasonix", topic="tg-307", **kw):
    kw.setdefault("created_at", NOW - 3600)
    kw.setdefault("updated_at", NOW - 3600)
    return ow.Row(kind="progress", item=item, debtor=debtor, owes=f"progress on {item}",
                  topic=topic, **kw)


def question(name="owed-rows-999", topic="tg-307", created=NOW - 3600):
    return ow.Row(kind="admin", item="", debtor=ow.ADMIN, owes=f"an answer on {name}",
                  topic=topic, key_extra=f"{topic}#q1234abcd", opened_by=f"WAIT line in {topic}",
                  created_at=created, updated_at=created)


class Registry:
    ready = True

    def __init__(self, records):
        self.records = records

    def keys(self, prefix=""):
        return [key for key in self.records if key.startswith(prefix)]

    def read(self, key):
        return self.records.get(key)

    def holds_lease(self):
        return True


def link(number=513, repo=REPO, phase="development", status="open"):
    return {"id": "L1", "provider": "github", "kind": "pr", "role": "work",
            "ref": f"https://github.com/{repo}/pull/{number}", "status": status,
            "phase": phase, "updated_at": iso(NOW - 7200)}


class TurnAdapter:
    def __init__(self, reply):
        self.reply = reply
        self.seen = []

    def transcript_roots(self):
        return []

    def accepts_explicit_username_delivery(self):
        return False

    async def respond(self, message):
        self.seen.append(message.text or "")
        return AdapterReply(text=self.reply, ok=True)


class DeleteBot:
    """Enough of a bot for the Admin-inbox link sync."""

    def __init__(self):
        self.sent = []
        self.deleted = []
        self.edited = []
        self._next = 100

    async def send_message(self, **kw):
        self._next += 1
        msg = SimpleNamespace(message_id=self._next)
        self.sent.append((kw, msg))
        return msg

    async def delete_message(self, **kw):
        self.deleted.append((int(kw["chat_id"]), int(kw["message_id"])))
        return True

    async def edit_message_text(self, **kw):
        self.edited.append(kw)
        return True

    async def edit_message_reply_markup(self, **kw):
        return True


def make_test_channel(tmp, reply="Working on it.", *, coordinating=True, inbox=False):
    ad = TurnAdapter(reply)
    limits = {"min_seconds_between_messages": 0, "min_seconds_between_agent_turns": 0,
              "selftest_seconds": 0, "stall_minutes": 30}
    if inbox:
        limits["admin_inbox_topic_id"] = 50
    cfg = make_config(
        agent={"alias": "Hermes", "name": "HermesBot", "role": "coordinator"},
        adapter={"type": "echo", "cwd": tmp},
        limits=limits,
        state={"dir": tmp},
    )
    channel = make_channel(cfg, adapter=ad)
    channel.bot = DeleteBot() if inbox else object()
    channel.topics.remember(GROUP, 307, "Presshub-export-worker")
    channel.topics.remember(GROUP, 308, "Swarmly Theme 7")
    store = ow.OwedStore("Hermes", state_dir=Path(tmp) / "owed-state",
                         clock=channel._clock)
    channel.owed_store = lambda: store
    channel.is_coordinator = lambda now=None: coordinating
    channel.routing_coordinator = lambda chat, thread: "Hermes" if coordinating else "Other"
    channel.current_coordinator = lambda *a, **k: "Hermes" if coordinating else "Other"
    channel.is_named_coordinator = lambda: coordinating
    # Drive the bot clock from the test.
    channel._test_clock["t"] = NOW
    return channel, store, ad


def peer_event(text="@HermesBot take a look", thread_id=307, message_id=10):
    return event(text, author_id=999, username="CodexBot", is_bot=True,
                 thread_id=thread_id, message_id=message_id)


def admin_event(text, thread_id=307, message_id=20, is_bot=False, date=None, *,
                real_ingress=True, raw=None, message_at=None):
    if raw is None and date is not None:
        raw = SimpleNamespace(date=datetime.datetime.fromtimestamp(
            date, datetime.timezone.utc))
    ev = event(text, author_id=ADMIN_ID, username="admin", is_bot=is_bot,
               thread_id=thread_id, message_id=message_id, raw=raw)
    ev.real_ingress = real_ingress
    if message_at is not None:
        ev.message_at = message_at
    return ev


class TestCoordinatorClosingLine(unittest.TestCase):

    def test_coordinator_closes_one_progress_row_and_leaves_the_item_and_other_rows(self):
        with TemporaryDirectory() as tmp:
            channel, store, _ad = make_test_channel(
                tmp, reply="Closing Reasonix's finished row.\n"
                           "OWED CLOSE: #513 @Reasonix — slices merged, nothing left for Reasonix")
            registry = Registry({K.topic(307): {"links": [link(513, REPO, "development")]}})
            channel.state_link.store = registry
            reasonix = progress("#513", "Reasonix", topic="tg-307")
            deepseek = progress("#513", "DeepSeek", topic="tg-307")
            other = progress("#602", "Codex", topic="tg-307")
            store.save_all([reasonix, deepseek, other])
            run(channel.handle_event(peer_event("@HermesBot please tidy #513")))
            rows = {row.id: row for row in store.load(include_gone=True)}
            self.assertFalse(rows[reasonix.id].is_open)
            self.assertTrue(rows[deepseek.id].is_open)
            self.assertTrue(rows[other.id].is_open)
            self.assertIn("Hermes", rows[reasonix.id].closed_by)
            self.assertIn("slices merged", rows[reasonix.id].closed_by)
            # The line is consumed, not posted as prose.
            posted = channel._test_sender.sent[-1]["text"]
            self.assertNotIn("OWED CLOSE:", posted)
            # The item's phase was not touched by the close.
            data = registry.read(K.topic(307))
            self.assertEqual(data["links"][0]["phase"], "development")

    def test_admin_answer_closes_the_question_row_and_removes_its_admin_inbox_link(self):
        with TemporaryDirectory() as tmp:
            channel, store, _ad = make_test_channel(
                tmp, reply="Your answer settles it.\n"
                           "OWED CLOSE: question owed-rows-999 — admin answered: file the issues",
                inbox=True)
            row = question("owed-rows-999", "tg-307", created=NOW - 3600)
            store.save_all([row])
            run(channel._sync_admin_owed_card(now=NOW))
            self.assertIn(f"owed:{row.id}", channel._inbox_links)
            link_mid = channel._inbox_links[f"owed:{row.id}"]["message_id"]
            admin = admin_event(
                "@HermesBot Please do file issues on these identified problems and close "
                "anything that should not be owed", message_id=77, date=NOW + 60)
            channel._test_clock["t"] = NOW + 60
            run(channel.handle_event(admin))
            saved = store.load(include_gone=True)[0]
            self.assertFalse(saved.is_open)
            self.assertIn("Hermes", saved.closed_by)
            self.assertIn("file the issues", saved.closed_by)
            self.assertIn("#77", saved.closed_by)
            self.assertNotIn(f"owed:{row.id}", channel._inbox_links)
            self.assertIn((GROUP, link_mid), channel.bot.deleted)

    def test_admin_row_stays_open_without_an_admin_message_after_it_was_opened(self):
        with TemporaryDirectory() as tmp:
            channel, store, _ad = make_test_channel(
                tmp, reply="Closing the question.\n"
                           "OWED CLOSE: question owed-rows-999 — answered")
            row = question("owed-rows-999", "tg-307", created=NOW - 60)
            store.save_all([row])
            # No admin message at all in this topic.
            run(channel.handle_event(peer_event("@HermesBot anything to close?", message_id=11)))
            saved = store.load(include_gone=True)[0]
            self.assertTrue(saved.is_open)
            self.assertIn("refused", channel._test_sender.sent[-1]["text"].lower())

    def test_an_admin_message_before_the_row_opened_does_not_count(self):
        with TemporaryDirectory() as tmp:
            channel, store, _ad = make_test_channel(
                tmp, reply="Closing the question.\n"
                           "OWED CLOSE: question owed-rows-999 — answered")
            channel._test_clock["t"] = NOW - 7200
            # The admin writes in the topic first...
            run(channel.handle_event(admin_event(
                "@HermesBot yes, go ahead", message_id=60, date=NOW - 7200)))
            # ...then the question row is opened later.
            channel._test_clock["t"] = NOW
            row = question("owed-rows-999", "tg-307", created=NOW - 60)
            store.save_all([row])
            # A peer's turn (not the admin's) carries the close line.
            channel._test_clock["t"] = NOW + 60
            run(channel.handle_event(peer_event("@HermesBot close it now", message_id=12)))
            saved = store.load(include_gone=True)[0]
            self.assertTrue(saved.is_open)
            self.assertIn("refused", channel._test_sender.sent[-1]["text"].lower())

    def test_a_bot_message_never_counts_as_the_admin_message(self):
        with TemporaryDirectory() as tmp:
            channel, store, _ad = make_test_channel(
                tmp, reply="Closing the question.\n"
                           "OWED CLOSE: question owed-rows-999 — answered")
            row = question("owed-rows-999", "tg-307", created=NOW - 60)
            store.save_all([row])
            # Carries the admin's numeric id, but it is a bot post.
            bot_as_admin = event("@HermesBot yes, go ahead", author_id=ADMIN_ID,
                                 username="admin", is_bot=True, thread_id=307,
                                 message_id=61)
            channel._test_clock["t"] = NOW + 60
            run(channel.handle_event(bot_as_admin))
            saved = store.load(include_gone=True)[0]
            self.assertTrue(saved.is_open)
            self.assertIn("refused", channel._test_sender.sent[-1]["text"].lower())

    def test_a_bot_that_is_not_the_topics_coordinator_is_refused(self):
        with TemporaryDirectory() as tmp:
            channel, store, _ad = make_test_channel(
                tmp, reply="Closing.\nOWED CLOSE: #513 @Reasonix — done",
                coordinating=False)
            row = progress("#513", "Reasonix", topic="tg-307")
            store.save_all([row])
            run(channel.handle_event(peer_event("@HermesBot tidy #513", message_id=13)))
            saved = store.load(include_gone=True)[0]
            self.assertTrue(saved.is_open)
            posted = channel._test_sender.sent[-1]["text"]
            self.assertIn("refused", posted.lower())
            self.assertNotIn("OWED CLOSE:", posted)

    def test_closing_presshub_513_does_not_touch_swarmly_513(self):
        with TemporaryDirectory() as tmp:
            channel, store, _ad = make_test_channel(
                tmp, reply="Closing the presshub row.\n"
                           "OWED CLOSE: #513 @Reasonix — presshub slices merged")
            registry = Registry({K.topic(307): {"links": [link(513, OTHER, "development")]}})
            channel.state_link.store = registry
            presshub = progress("#513", "Reasonix", topic="",
                                opened_by=f"WAIT line in tg-307 repo={OTHER}")
            swarmly = progress("#513", "DeepSeek", topic="",
                               opened_by=f"WAIT line in tg-308 repo={REPO}")
            store.save_all([presshub, swarmly])
            run(channel.handle_event(peer_event("@HermesBot close #513", message_id=14)))
            rows = {row.id: row for row in store.load(include_gone=True)}
            self.assertFalse(rows[presshub.id].is_open)
            self.assertTrue(rows[swarmly.id].is_open)

    def test_a_close_aimed_at_another_repository_is_refused(self):
        with TemporaryDirectory() as tmp:
            channel, store, _ad = make_test_channel(
                tmp, reply="Closing the other repo's row.\n"
                           "OWED CLOSE: owner/swarmly#513 @Reasonix — done")
            registry = Registry({K.topic(307): {"links": [link(513, OTHER, "development")]}})
            channel.state_link.store = registry
            row = progress("#513", "Reasonix", topic="",
                           opened_by=f"WAIT line in tg-307 repo={OTHER}")
            store.save_all([row])
            run(channel.handle_event(peer_event("@HermesBot close #513", message_id=15)))
            saved = store.load(include_gone=True)[0]
            self.assertTrue(saved.is_open)
            self.assertIn("refused", channel._test_sender.sent[-1]["text"].lower())

    def test_closing_a_row_is_not_an_approval(self):
        with TemporaryDirectory() as tmp:
            channel, store, _ad = make_test_channel(
                tmp, reply="Closing.\nOWED CLOSE: #513 @Codex — slices merged")
            codex = progress("#513", "Codex", topic="tg-307")
            store.save_all([codex])
            run(channel.handle_event(peer_event("@HermesBot tidy #513", message_id=16)))
            self.assertFalse(store.load(include_gone=True)[0].is_open)
            self.assertFalse(hasattr(channel.state_link, "approvals")
                             and channel.state_link.approvals)


    def test_an_admin_message_dated_before_the_row_processed_later_does_not_count(self):
        """Security review 1: the gate uses the message's Telegram date, not processing time."""
        with TemporaryDirectory() as tmp:
            channel, store, _ad = make_test_channel(
                tmp, reply="Closing the question.\n"
                           "OWED CLOSE: question owed-rows-999 — answered")
            row = question("owed-rows-999", "tg-307", created=NOW - 60)
            store.save_all([row])
            channel._test_clock["t"] = NOW + 60
            # Dated two hours before the row opened, processed long after it.
            admin = admin_event(
                "@HermesBot yes, go ahead", message_id=66, date=NOW - 7200)
            run(channel.handle_event(admin))
            saved = store.load(include_gone=True)[0]
            self.assertTrue(saved.is_open)
            self.assertIn("refused", channel._test_sender.sent[-1]["text"].lower())

    def test_a_replayed_admin_message_that_lost_its_date_does_not_count(self):
        """Security review 1: a replay without its original date is not the admin's word."""
        with TemporaryDirectory() as tmp:
            channel, store, _ad = make_test_channel(
                tmp, reply="Closing the question.\n"
                           "OWED CLOSE: question owed-rows-999 — answered")
            row = question("owed-rows-999", "tg-307", created=NOW - 60)
            store.save_all([row])
            channel._test_clock["t"] = NOW + 60
            admin = admin_event(
                "@HermesBot yes, go ahead", message_id=67, raw=None,
                real_ingress=False)
            run(channel.handle_event(admin))
            saved = store.load(include_gone=True)[0]
            self.assertTrue(saved.is_open)
            self.assertIn("refused", channel._test_sender.sent[-1]["text"].lower())

    def test_the_message_date_is_kept_across_an_inbox_replay(self):
        from swarmly.telegram.channel import ChannelEvent
        from swarmly.telegram.inbox import _event_data, event_from
        with TemporaryDirectory() as tmp:
            channel, _store, _ad = make_test_channel(tmp)
            user = SimpleNamespace(id=ADMIN_ID, username="admin", is_bot=False)
            message = SimpleNamespace(
                text="@HermesBot yes", from_user=user,
                chat=SimpleNamespace(id=GROUP), message_id=68,
                is_topic_message=True, message_thread_id=307,
                date=datetime.datetime.fromtimestamp(NOW, datetime.timezone.utc))
            ev = channel.event_from_aiogram(message)
            rebuilt = event_from(_event_data(ev), ChannelEvent)
            self.assertEqual(getattr(rebuilt, "message_at", None), NOW)

    def test_an_older_delayed_admin_message_does_not_regress_the_newest_date(self):
        """Fix-first round 2: keep the newest admin date, not the last one processed."""
        with TemporaryDirectory() as tmp:
            channel, store, ad = make_test_channel(tmp, reply="Noted.")
            row = question("owed-rows-999", "tg-307", created=NOW - 60)
            store.save_all([row])
            channel._test_clock["t"] = NOW + 60
            # The newer admin message is processed first and does not close the row.
            run(channel.handle_event(admin_event(
                "@HermesBot yes, go ahead", message_id=70, date=NOW + 60)))
            self.assertTrue(store.load(include_gone=True)[0].is_open)
            # A delayed older admin message arrives later; the coordinator's turn tries to
            # close the row, which is valid because the newer admin message postdated it.
            ad.reply = ("Closing the question.\n"
                        "OWED CLOSE: question owed-rows-999 — answered")
            run(channel.handle_event(admin_event(
                "@HermesBot older reply", message_id=66, date=NOW - 7200,
                real_ingress=False, message_at=NOW - 7200)))
            saved = store.load(include_gone=True)[0]
            self.assertFalse(saved.is_open)
            self.assertIn("#70", saved.closed_by)
            self.assertNotIn("#66", saved.closed_by)

    def test_a_replayed_older_admin_message_does_not_block_a_newer_answer(self):
        """A paused-queue replay of an old message keeps the newer message's date."""
        with TemporaryDirectory() as tmp:
            channel, store, ad = make_test_channel(tmp, reply="Noted.")
            row = question("owed-rows-999", "tg-307", created=NOW - 60)
            store.save_all([row])
            channel._test_clock["t"] = NOW + 60
            run(channel.handle_event(admin_event(
                "@HermesBot yes, go ahead", message_id=71, date=NOW + 60)))
            ad.reply = ("Closing the question.\n"
                        "OWED CLOSE: question owed-rows-999 — answered")
            self.assertTrue(channel._admin_topic_msgs)
            recorded = next(iter(channel._admin_topic_msgs.values()))
            self.assertEqual(float(recorded.get("at", 0.0)), NOW + 60)
            # The replay carries its original (older) date, so it must not overwrite NOW+60.
            run(channel.handle_event(admin_event(
                "@HermesBot replayed old message", message_id=65, date=NOW - 7200,
                real_ingress=False, message_at=NOW - 7200)))
            recorded = next(iter(channel._admin_topic_msgs.values()))
            self.assertEqual(float(recorded.get("at", 0.0)), NOW + 60)
            self.assertFalse(store.load(include_gone=True)[0].is_open)

    def test_an_unresolved_topic_coordinator_is_refused_not_the_global_coordinator(self):
        """Security review 2: no resolved topic coordinator means refuse (no global fallback)."""
        with TemporaryDirectory() as tmp:
            channel, store, _ad = make_test_channel(
                tmp, reply="Closing.\nOWED CLOSE: #513 @Reasonix — done")
            row = progress("#513", "Reasonix", topic="tg-307")
            store.save_all([row])
            channel.routing_coordinator = lambda chat, thread: ""
            channel._topic_coordinator = lambda event: ""
            channel.is_coordinator = lambda now=None: True
            run(channel.handle_event(peer_event("@HermesBot tidy #513", message_id=17)))
            saved = store.load(include_gone=True)[0]
            self.assertTrue(saved.is_open)
            self.assertIn("refused", channel._test_sender.sent[-1]["text"].lower())

    def test_both_issue_examples_clear_in_one_reply_without_any_admin_command(self):
        with TemporaryDirectory() as tmp:
            channel, store, _ad = make_test_channel(
                tmp,
                reply="Clearing the finished rows and the answered question.\n"
                      "OWED CLOSE: #513 @Reasonix — slices merged\n"
                      "OWED CLOSE: #513 @DeepSeek — slices merged\n"
                      "OWED CLOSE: #513 @Antigravity — slices merged\n"
                      "OWED CLOSE: question owed-rows-999 — admin answered: file the issues")
            channel.state_link.store = Registry(
                {K.topic(307): {"links": [link(513, OTHER, "development")]}})
            rows = [progress("#513", "Reasonix", topic="", opened_by=f"WAIT line in tg-307 repo={OTHER}"),
                    progress("#513", "DeepSeek", topic="", opened_by=f"WAIT line in tg-307 repo={OTHER}"),
                    progress("#513", "Antigravity", topic="", opened_by=f"WAIT line in tg-307 repo={OTHER}"),
                    question("owed-rows-999", "tg-307", created=NOW - 3600)]
            store.save_all(rows)
            admin = admin_event(
                "@HermesBot Please do file issues on these identified problems and close "
                "anything that should not be owed", message_id=88, date=NOW + 60)
            channel._test_clock["t"] = NOW + 60
            run(channel.handle_event(admin))
            self.assertEqual([r.id for r in store.open_rows(now=NOW + 60)], [])
            posted = channel._test_sender.sent[-1]["text"]
            self.assertNotIn("OWED CLOSE:", posted)


class TestStaleRowClosedOnCoordinatorReminder(unittest.TestCase):
    def test_a_finished_item_row_closes_instead_of_waking_the_coordinator(self):
        with TemporaryDirectory() as tmp:
            channel, store, _ad = make_test_channel(tmp, reply="should not run")
            channel._test_clock["t"] = NOW
            link_done = link(513, REPO, phase="done", status="closed")
            channel.state_link.store = Registry({K.topic(307): {"links": [link_done]}})
            row = progress("#513", "Reasonix", topic="tg-307", stalls=1)
            channel._test_clock["t"] = NOW - 3600
            store.save_all([row])
            channel._test_clock["t"] = NOW
            turns = []
            channel._run_owed_task = lambda text, chat, thread, name: turns.append(
                (text, chat, thread, name))
            channel.owed_guard_tick(now=NOW)
            saved = store.load(include_gone=True)[0]
            self.assertFalse(saved.is_open)
            self.assertIn("Hermes", saved.closed_by)
            self.assertEqual(turns, [])


    def test_a_handoff_in_a_finished_topic_closes_instead_of_waking_the_coordinator(self):
        with TemporaryDirectory() as tmp:
            channel, store, _ad = make_test_channel(tmp, reply="should not run")
            channel.state_link.store = Registry({K.topic(307): {"links": [
                link(513, REPO, phase="done", status="closed")]}})
            row = ow.Row(kind="handoff", item="", debtor="Codex", owes="an answer",
                         topic="tg-307", key_extra="tg-307", stalls=1,
                         created_at=NOW - 20000, updated_at=NOW - 20000)
            channel._test_clock["t"] = NOW - 20000
            store.save_all([row])
            channel._test_clock["t"] = NOW
            turns = []
            channel._run_owed_task = lambda text, chat, thread, name: turns.append(
                (text, chat, thread, name))
            channel.owed_guard_tick(now=NOW)
            saved = store.load(include_gone=True)[0]
            self.assertFalse(saved.is_open)
            self.assertIn("work is done", saved.closed_by)
            self.assertEqual(turns, [])


class TestTheAdminIsNeverAskedForTheCommand(unittest.TestCase):

    def test_the_coordinator_role_says_how_to_manage_the_owed_list(self):
        from swarmly.telegram.roles import load_role
        text = load_role("coordinator").instructions
        self.assertIn("OWED CLOSE", text)
        self.assertNotIn("/owed close", text)
        self.assertIn("owed", text.lower())

    def test_guard_reminders_do_not_ask_the_admin_for_the_command(self):
        row = ow.Row(kind="handoff", item="", debtor="Codex", owes="an answer", topic="tg-1",
                     created_at=1000.0, updated_at=1000.0)
        for step in guard.STALL_STEPS:
            self.assertNotIn("/owed close", guard.stall_text(row, step, minutes=30))
        ci = ow.Row(kind="ci", item="#626", debtor=ow.CI, owes="a result", head="4030f133",
                    topic="tg-1", updated_at=1000.0)
        for step in (guard.STALL_COORDINATOR, guard.STALL_ADMIN):
            self.assertNotIn("/owed close", guard.ci_wait_text(ci, step, minutes=61))

    def test_parked_and_escalated_notices_go_to_the_coordinator_without_the_command(self):
        channel, store, _ad = make_test_channel_with_bus()
        self.addCleanup(channel._test_temps[0].cleanup)
        self.addCleanup(channel._test_temps[1].cleanup)
        channel.current_coordinator = lambda *a, **k: "Hermes"
        channel.is_coordinator = lambda now=None: True
        channel.topics.remember(GROUP, 307, "Presshub-export-worker")
        channel._run_owned = []
        channel._run_own_task = lambda text, chat, thread, name: channel._run_owned.append(
            (text, chat, thread, name))
        channel._post_notice = lambda text, chat, thread: None
        # An ignored wake escalates; the notice goes to the coordinator, not to the admin.
        row = ow.Row(kind="verdict", item="#513", debtor="Hermes", owes="a verdict on abc1234",
                     head="abc1234", topic="tg-307", observed="green", woken="green",
                     wakes=2, created_at=NOW - 3600, updated_at=NOW - 3600)
        store.save_all([row])
        channel.owed_wake_tick(now=NOW)
        text = " ".join(item[0] for item in channel._run_owned)
        self.assertNotIn("/owed close", text)
        self.assertTrue(text)


def make_test_channel_with_bus():
    tmp, bus, ad_channel = TemporaryDirectory(), TemporaryDirectory(), None
    ad = TurnAdapter("ok")
    cfg = make_config(
        agent={"alias": "Hermes", "name": "HermesBot", "role": "coordinator"},
        adapter={"type": "echo", "cwd": tmp.name},
        fallback={"gitbus_root": bus.name, "gitbus_ref": ""},
        state={"dir": tmp.name},
    )
    channel = make_channel(cfg, adapter=ad)
    channel.bot = object()
    channel.topics.remember(GROUP, 307, "Presshub-export-worker")
    store = ow.OwedStore("Hermes", state_dir=Path(tmp.name) / "owed-state",
                         clock=channel._clock)
    channel.owed_store = lambda: store
    channel._test_temps = (tmp, bus)
    channel._test_clock["t"] = NOW
    return channel, store, ad


if __name__ == "__main__":
    unittest.main()
