"""The project brief: built from the store, sent once per session, capped (§6.3, 5.4 #645).

A project coordinator's turns in the project's topics carry a short brief built in code from
the store -- repo, state, members and roles, open items and owed rows -- instead of spending
a search on every turn. It is capped at 1,500 characters and sent once per adapter session.
"""

from __future__ import annotations

import asyncio
import unittest

from swarmly.state import keys as K
from swarmly.state.telegram_store import TelegramStore
from swarmly.telegram.adapters import EchoAdapter
from swarmly.telegram.adapters.base import AdapterReply
from swarmly.telegram.owed import Row
from swarmly.telegram.presence import Presence, Pulse
from tests.test_state_store import Clock, FakeGroup, FakeIO
from tests.test_telegram_channel import ADMIN_ID, event, make_channel, make_config

GROUP = -1001234567890
PROJECT = "app"
TOPIC = 9645
UNBOUND = 9650
NOW = "2026-01-01T00:00:00Z"
MEMBERS = {"Reasonix": {"roles": ["coordinator"]},
           "Hermes": {"roles": ["reviewer"]},
           "Codex": {"roles": ["developer"]}}


def tracking(item="651", ident="L1", status=None):
    link = {"id": ident, "provider": "github", "kind": "issue", "role": "tracking",
            "ref": f"https://github.com/org/app/issues/{item}", "title": f"#{item} tracking",
            "added_by": "Hermes", "added_at": NOW}
    if status is not None:
        link["status"] = status
    return link


def work(item="645", phase="development", status="open", ident="L2"):
    return {"id": ident, "provider": "github", "kind": "issue", "role": "work",
            "ref": f"https://github.com/org/app/issues/{item}", "title": f"#{item} brief",
            "status": status, "phase": phase, "added_by": "Hermes", "added_at": NOW}


class SessionAdapter(EchoAdapter):
    """A runtime that resumes one session per discussion (Claude-thread, Reasonix, dsh)."""

    KEEPS_TOPIC_SESSION = True

    def __init__(self, session="s-1"):
        super().__init__("Hermes")
        self.session = session

    def session_for(self, context_id):
        return self.session


class Recorder(SessionAdapter):
    """A session-resuming runtime that keeps every prompt it is handed."""

    def __init__(self):
        super().__init__("s-1")
        self.prompts = []

    async def respond(self, message):
        self.prompts.append(message.text)
        return AdapterReply(text="[Hermes] noted")


class LostSession(Recorder):
    """A resumable runtime whose session is gone: it starts a replacement from ``fresh_text``."""

    async def respond(self, message):
        self.prompts.append(message.fresh_text or "")
        return AdapterReply(text="[Hermes] noted")


class LazySessionAdapter(SessionAdapter):
    """Like Reasonix/dsh: fresh on a topic until the first turn makes its session."""

    def __init__(self):
        super().__init__(None)

    def topic_mode(self, context_id):
        return "session" if self.session else "fresh"


class BriefCase(unittest.TestCase):
    """A real store over a fake Telegram group, as the other state-store tests build one."""

    def setUp(self):
        self.loop = asyncio.new_event_loop()
        self.addCleanup(self.loop.close)
        self.server = Clock()
        self.group = FakeGroup(self.server)

    def channel(self, alias="Hermes", *, up=("Hermes",), down=("Reasonix",), members=None,
                topics=(TOPIC,)):
        config = make_config(
            agent={"alias": alias},
            state={"backend": "telegram"},
            projects={PROJECT: {"repo": "org/app", "topics": list(topics),
                                "members": dict(members or MEMBERS)}})
        channel = make_channel(config)
        store = TelegramStore(alias, FakeIO(self.group, alias), clock=self.server)
        store.CONFIRM_SECONDS = 0.0
        self.group.stores[alias] = store
        self.loop.run_until_complete(store.start())
        channel.state_link.store = store
        channel._lease_clock = self.server
        channel.__dict__["_loop"] = self.loop
        channel.presence_clock = self.server
        table = Presence(self.server(), down_after=60.0, grace=0.0)
        channel._presence = table
        for who in up:
            table.note(Pulse(alias=who, at=self.server()))
        for who in down:
            table.note(Pulse(alias=who, at=self.server() - 120.0))
        return channel, store

    # -- seeding the store ------------------------------------------------------------
    def swarm_lease(self, store, holder="Hermes"):
        """The swarm lease, claimed by its own holder (a claim in another name is refused)."""
        self.loop.run_until_complete(store.write(
            "lease", {"holder": holder, "term": 1, "ttl": 600.0}, confirm=True))

    def project_lease(self, channel, holder="Hermes"):
        """The project lease claim this channel makes: Hermes by default (Reasonix is down)."""
        claims = channel.check_project_leases(now=self.server())
        self.assertEqual([claim.alias for claim in claims], [holder], claims)

    def topic(self, store, links, thread=TOPIC, title="Project app", status="open",
              archived=False):
        record = {"topic_id": thread, "chat_id": GROUP, "title": title, "status": status,
                  "opened_by": "Hermes", "opened_at": NOW, "links": list(links),
                  "agents": {}, "history": []}
        if archived:
            record["archived"] = True
        self.loop.run_until_complete(store.write(K.topic(thread), record, confirm=True))

    def owed(self, alias="DeepSeek", *, rows=None):
        store = TelegramStore(alias, FakeIO(self.group, alias), clock=self.server)
        store.CONFIRM_SECONDS = 0.0
        self.group.stores[alias] = store
        self.loop.run_until_complete(store.start())
        rows = rows or [Row(kind="progress", item="#645", debtor=alias,
                            owes="a progress report", topic=f"tg-{TOPIC}")]
        self.loop.run_until_complete(store.write(
            K.agent(alias, "owed"), {"rows": [row.to_dict() for row in rows]}, confirm=True))

    def message(self, thread=TOPIC, message_id=1):
        return event("@here what is left on the round?", author_id=ADMIN_ID, username="alice",
                     is_bot=False, thread_id=thread, chat_id=GROUP, message_id=message_id)

    def note(self, channel, thread=TOPIC):
        """The brief the channel would prepend -- an assertion, not an AttributeError, red."""
        self.assertTrue(callable(getattr(channel, "_project_brief_note", None)),
                        "the channel builds no project brief")
        return channel._project_brief_note(self.message(thread))


class AcceptanceTests(BriefCase):
    """The slice's done-when: built from the store, once per session, under the cap."""

    def test_the_turn_carries_the_brief_through_the_production_entry_point(self):
        """handle_event is how a Telegram update arrives: the brief must ride that turn."""
        # 5.8 (§6.2): a project with one member online is auto-paused before any turn, so the
        # fixture keeps a second member up; the brief is still the only thing under test.
        channel, store = self.channel(up=("Hermes", "Codex"))
        self.swarm_lease(store)
        self.project_lease(channel)
        self.topic(store, [tracking(), work()])
        self.owed()
        self.loop.run_until_complete(store.refresh())
        recorder = Recorder()
        channel._adapter_for = lambda chat_id, thread_id: recorder

        self.loop.run_until_complete(channel.handle_event(self.message()))
        self.assertEqual(len(recorder.prompts), 1, recorder.prompts)
        prompt = recorder.prompts[0]
        self.assertIn("Project brief for app", prompt)
        self.assertIn("repo org/app", prompt)
        self.assertIn("#651 (tracking)", prompt)
        self.assertLess(prompt.index("Project brief for app"),
                        prompt.index("what is left on the round?"))    # prepended

        self.loop.run_until_complete(channel.handle_event(self.message(message_id=2)))
        self.assertEqual(len(recorder.prompts), 2, recorder.prompts)
        self.assertNotIn("Project brief", recorder.prompts[1])          # same session

    def test_a_replacement_session_still_gets_the_brief(self):
        """Fix-first #665: a lost session answers from fresh_text, which dropped the brief."""
        # 5.8 (§6.2): keep a second member up, or the auto-pause drops the turn itself.
        channel, store = self.channel(up=("Hermes", "Codex"))
        self.swarm_lease(store)
        self.project_lease(channel)
        self.topic(store, [tracking(), work()])
        recorder = LostSession()
        channel._adapter_for = lambda chat_id, thread_id: recorder

        self.loop.run_until_complete(channel.handle_event(self.message()))
        self.assertEqual(len(recorder.prompts), 1, recorder.prompts)
        prompt = recorder.prompts[0]
        # The positive control: it is a whole fresh prompt, not an empty fallback.
        self.assertIn("what is left on the round?", prompt)
        self.assertIn("Project brief for app", prompt)
        self.assertIn("#651 (tracking)", prompt)

    def test_a_project_coordinator_gets_the_brief_from_the_store(self):
        channel, store = self.channel()
        self.swarm_lease(store)
        self.project_lease(channel)
        self.topic(store, [tracking(), work()])
        self.owed()
        self.loop.run_until_complete(store.refresh())

        note = self.note(channel)
        self.assertIn("Project brief for app", note)
        self.assertIn("repo org/app", note)
        self.assertIn("state active", note)
        self.assertIn("Reasonix (coordinator)", note)
        self.assertIn("Hermes (reviewer)", note)
        self.assertIn("#651 (tracking)", note)
        self.assertIn("#645 (not started)", note)
        self.assertIn("DeepSeek owes a progress report for #645", note)
        self.assertLessEqual(len(note.strip()), 1500)

    def test_a_non_coordinator_gets_no_brief(self):
        hermes, hstore = self.channel("Hermes", up=("Hermes", "Reasonix"), down=())
        reasonix, rstore = self.channel("Reasonix", up=("Hermes", "Reasonix"), down=())
        self.project_lease(reasonix, "Reasonix")
        self.loop.run_until_complete(hstore.refresh())
        self.assertEqual(hermes.routing_coordinator(GROUP, TOPIC), "Reasonix")
        self.assertEqual(self.note(hermes), "")

    def test_only_open_work_items_and_tracking_issues_are_listed(self):
        channel, store = self.channel()
        self.swarm_lease(store)
        self.project_lease(channel)
        reference = {"id": "L4", "provider": "github", "kind": "doc", "role": "reference",
                     "ref": "https://github.com/org/app/issues/647", "title": "#647 notes",
                     "added_by": "Hermes", "added_at": NOW}
        self.topic(store, [tracking(), work("645"),
                           work("646", status="closed", ident="L3"), reference])
        note = self.note(channel)
        self.assertIn("#645 (not started)", note)
        self.assertIn("#651 (tracking)", note)
        self.assertNotIn("#646", note)
        self.assertNotIn("#647", note)

    def test_a_closed_tracking_link_is_not_listed(self):
        """#670: a closed tracking link leaves the brief; an open one stays."""
        channel, store = self.channel()
        self.swarm_lease(store)
        self.project_lease(channel)
        self.topic(store, [tracking(), tracking("652", ident="L3", status="closed")])
        note = self.note(channel)
        self.assertIn("#651 (tracking)", note)              # positive control
        self.assertNotIn("#652", note)

    def test_a_closed_topic_record_is_not_listed(self):
        """#670: a closed topic's links leave the brief; an open topic's stay."""
        other = TOPIC + 1
        channel, store = self.channel(topics=(TOPIC, other))
        self.swarm_lease(store)
        self.project_lease(channel)
        self.topic(store, [tracking("652", ident="L3"), work("645")],
                   thread=other, title="Closed round", status="closed")
        self.topic(store, [tracking()])
        note = self.note(channel)
        self.assertIn("#651 (tracking)", note)              # positive control
        self.assertNotIn("#652", note)
        self.assertNotIn("#645", note)

    def test_an_archived_topic_record_is_not_listed(self):
        """#708: an archived topic record counts as closed, like the rest of the code."""
        other = TOPIC + 1
        channel, store = self.channel(topics=(TOPIC, other))
        self.swarm_lease(store)
        self.project_lease(channel)
        self.topic(store, [tracking("652", ident="L3"), work("645")],
                   thread=other, title="Archived round", status="open", archived=True)
        self.topic(store, [tracking()])
        note = self.note(channel)
        self.assertIn("#651 (tracking)", note)              # positive control
        self.assertNotIn("#652", note)
        self.assertNotIn("#645", note)

    def test_capitalised_closed_statuses_are_normalised(self):
        """#709: mixed-case statuses are normalised for topic records and links."""
        other = TOPIC + 1
        channel, store = self.channel(topics=(TOPIC, other))
        self.swarm_lease(store)
        self.project_lease(channel)
        self.topic(store, [tracking("652", ident="L3"), work("645")],
                   thread=other, title="Closed round", status="Closed")
        self.topic(store, [tracking("651", ident="L1", status="Open"),
                           tracking("653", ident="L4", status="CLOSED"),
                           work("646", status="Closed", ident="L5")],
                   title="Open round", status="Open")
        note = self.note(channel)
        self.assertIn("#651 (tracking)", note)              # positive control: mixed-case Open
        self.assertNotIn("#652", note)
        self.assertNotIn("#645", note)
        self.assertNotIn("#653", note)
        self.assertNotIn("#646", note)

    def test_owed_rows_outside_the_project_are_left_out(self):
        channel, store = self.channel()
        self.swarm_lease(store)
        self.project_lease(channel)
        self.topic(store, [work()])
        self.owed(rows=[
            Row(kind="progress", item="#645", debtor="DeepSeek", owes="a report"),
            Row(kind="progress", item="#999", debtor="Codex", owes="a fix"),
            Row(kind="handoff", item="", debtor="Reasonix", owes="an answer", topic="tg-1"),
        ])
        self.loop.run_until_complete(store.refresh())
        note = self.note(channel)
        self.assertIn("DeepSeek owes a report for #645", note)
        self.assertNotIn("#999", note)
        self.assertNotIn("Reasonix owes an answer", note)

    def test_a_paused_project_record_is_reflected_at_once(self):
        channel, store = self.channel()
        self.swarm_lease(store)
        self.project_lease(channel)
        self.topic(store, [tracking()])
        self.loop.run_until_complete(store.write(
            K.project(PROJECT), {"repo": "org/app", "state": "paused", "topics": [TOPIC],
                                 "members": dict(MEMBERS)}, confirm=True))
        note = self.note(channel)
        self.assertIn("state paused", note)
        self.assertNotIn("state active", note)

    def test_a_fresh_runtime_carries_the_brief_each_turn(self):
        channel, store = self.channel()
        self.swarm_lease(store)
        self.project_lease(channel)
        self.topic(store, [tracking()])
        channel._adapter_for = lambda chat_id, thread_id: EchoAdapter("Hermes")
        self.assertIn("Project brief for app", self.note(channel))
        self.assertIn("Project brief for app", self.note(channel))     # its own session

    def test_the_first_session_a_fresh_runtime_starts_is_remembered(self):
        channel, store = self.channel()
        self.swarm_lease(store)
        self.project_lease(channel)
        self.topic(store, [tracking()])
        adapter = LazySessionAdapter()
        channel._adapter_for = lambda chat_id, thread_id: adapter
        first = self.message()
        self.assertIn("#651 (tracking)", channel._project_brief_note(first))
        adapter.session = "s-1"                 # the turn this prompt started made a session
        channel._project_brief_turn_ran(first)
        self.assertEqual(self.note(channel), "")        # that session already holds the brief

    def test_a_session_lost_during_the_turn_is_remembered_under_the_new_one(self):
        channel, store = self.channel()
        self.swarm_lease(store)
        self.project_lease(channel)
        self.topic(store, [tracking()])
        adapter = SessionAdapter("s-1")
        channel._adapter_for = lambda chat_id, thread_id: adapter
        first = self.message()
        self.assertIn("Project brief for app", channel._project_brief_note(first))
        adapter.session = "s-2"                 # the run lost s-1, restarted on s-2
        channel._project_brief_turn_ran(first)
        self.assertEqual(self.note(channel), "")

    def test_the_brief_is_sent_once_per_session_and_again_when_it_changes(self):
        channel, store = self.channel()
        self.swarm_lease(store)
        self.project_lease(channel)
        self.topic(store, [tracking()])
        channel._adapter_for = lambda chat_id, thread_id: SessionAdapter()
        first = self.message()
        note = channel._project_brief_note(first)
        self.assertIn("#651 (tracking)", note)
        channel._project_brief_turn_ran(first)
        self.assertEqual(self.note(channel), "")                        # same session, same text
        self.topic(store, [tracking(), work("700", ident="L3")])         # the store changed
        third = self.message()
        changed = channel._project_brief_note(third)
        self.assertIn("#700 (not started)", changed)
        channel._project_brief_turn_ran(third)
        self.assertEqual(self.note(channel), "")

    def test_a_new_session_after_a_rotation_gets_the_brief_again(self):
        channel, store = self.channel()
        self.swarm_lease(store)
        self.project_lease(channel)
        self.topic(store, [tracking()])
        adapter = SessionAdapter("s-1")
        channel._adapter_for = lambda chat_id, thread_id: adapter
        first = self.message()
        self.assertIn("Project brief for app", channel._project_brief_note(first))
        channel._project_brief_turn_ran(first)
        adapter.session = "s-2"                                        # /rotate retired s-1
        self.assertIn("Project brief for app", self.note(channel))

    def test_general_and_an_unbound_topic_get_no_brief(self):
        channel, store = self.channel()
        self.swarm_lease(store)
        self.project_lease(channel)
        self.assertEqual(self.note(channel, thread=None), "")
        self.assertEqual(self.note(channel, thread=UNBOUND), "")

    def test_the_brief_stays_under_the_cap_end_to_end(self):
        members = dict(MEMBERS)
        for index in range(40):
            members[f"Member{index}"] = {"roles": ["reviewer", "developer"]}
        channel, store = self.channel(members=members)
        self.swarm_lease(store)
        self.project_lease(channel)
        self.topic(store, [work(f"{700 + index}", ident=f"L{index}") for index in range(80)])
        note = self.note(channel)
        self.assertLessEqual(len(note.strip()), 1500)
        self.assertIn("…", note)


class RenderTests(unittest.TestCase):
    """The brief block itself: every section, and the cap."""

    def brief(self, **overrides):
        from swarmly.telegram.project_brief import Brief
        data = dict(key="app", repo="org/app", state="active",
                    members=(("Reasonix", ("coordinator",)), ("Hermes", ("reviewer",))),
                    open_items=("#651 (tracking)",), owed=("DeepSeek owes a report for #651",))
        data.update(overrides)
        return Brief(**data)

    def render(self, brief, **kwargs):
        from swarmly.telegram.project_brief import render
        return render(brief, **kwargs)

    def test_render_names_every_section(self):
        text = self.render(self.brief())
        self.assertIn("Project brief for app", text)
        self.assertIn("repo org/app", text)
        self.assertIn("state active", text)
        self.assertIn("Reasonix (coordinator)", text)
        self.assertIn("Hermes (reviewer)", text)
        self.assertIn("#651 (tracking)", text)
        self.assertIn("DeepSeek owes a report for #651", text)
        self.assertTrue(text.endswith("]"))

    def test_render_says_none_when_nothing_is_open(self):
        text = self.render(self.brief(open_items=(), owed=()))
        self.assertIn("Open: none.", text)
        self.assertNotIn("Owed:", text)

    def test_render_never_exceeds_the_cap_and_marks_the_cut(self):
        members = tuple((f"Member{index}", ("reviewer", "developer")) for index in range(60))
        text = self.render(self.brief(members=members))
        self.assertLessEqual(len(text), 1500)
        self.assertIn("…", text)

    def test_render_keeps_open_and_owed_at_cap_with_memory_count_before_owed(self):
        text = self.render(self.brief(pending_candidates=3))
        self.assertIn("Memory: 3 candidates pending.", text)
        self.assertIn("Memory: 1 candidate pending.",
                      self.render(self.brief(pending_candidates=1)))
        self.assertLess(text.index("Memory: 3 candidates pending."), text.index("Owed:"))
        self.assertNotIn("Lesson candidates", text)      # only the count is always-on
        members = tuple((f"Member{index}", ("reviewer", "developer")) for index in range(60))
        tight = self.brief(
            members=members,
            open_items=tuple(f"#{700 + index} (development)" for index in range(40)),
            owed=tuple(f"DeepSeek owes a report for #{700 + index}" for index in range(20)),
            pending_candidates=4)
        rendered = self.render(tight)
        self.assertLessEqual(len(rendered), 1500)
        self.assertIn("Open:", rendered)
        self.assertIn("Owed:", rendered)
        self.assertIn("Memory: 4 candidates pending.", rendered)
        self.assertTrue(rendered.endswith("]"))

    def test_a_brief_that_fits_is_not_marked(self):
        text = self.render(self.brief())
        self.assertNotIn("…", text)

    def test_the_cap_is_the_documented_one(self):
        from swarmly.telegram.project_brief import BRIEF_CAP
        self.assertEqual(BRIEF_CAP, 1500)

    def test_plan_pointer_names_the_open_tracking_issue(self):
        """#686: the brief's open tracking issue is the project's living plan."""
        pointer = self.plan_pointer(self.brief(open_items=("#651 (tracking)",)))
        self.assertEqual(pointer, "Read the plan in #651 before acting.")

    def plan_pointer(self, brief):
        from swarmly.telegram import project_brief
        self.assertTrue(callable(getattr(project_brief, "plan_pointer", None)),
                        "project_brief has no plan pointer")
        return project_brief.plan_pointer(brief)

    def test_plan_pointer_names_each_tracking_issue_in_order(self):
        brief = self.brief(open_items=("#651 (tracking)", "#700 (not started)",
                                       "#652 (tracking)"))
        self.assertEqual(self.plan_pointer(brief),
                         "Read the plan in #651, #652 before acting.")

    def test_plan_pointer_is_empty_without_a_tracking_issue(self):
        self.assertEqual(self.plan_pointer(self.brief(open_items=("#700 (not started)",))), "")
        self.assertEqual(self.plan_pointer(self.brief(open_items=())), "")


class SessionKeyTests(unittest.TestCase):
    """Which turns are their own session, so the channel knows whether it may cache."""

    def key(self, adapter, context="tg-9645"):
        from swarmly.telegram.project_brief import session_key
        return session_key(adapter, context)

    def test_a_fresh_runtime_has_no_session_key(self):
        self.assertIsNone(self.key(EchoAdapter("Hermes")))

    def test_a_resuming_runtime_keys_by_its_session(self):
        self.assertEqual(self.key(SessionAdapter("s-9")), "s-9")

    def test_claude_names_its_session_through_prompt_session_key(self):
        class Claude:
            def topic_mode(self, context_id):
                return "session"

            def prompt_session_key(self, context_id):
                return "claude-9"
        self.assertEqual(self.key(Claude()), "claude-9")

    def test_a_runtime_with_no_session_id_cannot_be_cached(self):
        class Nameless:
            def topic_mode(self, context_id):
                return "session"
        self.assertIsNone(self.key(Nameless()))


if __name__ == "__main__":      # pragma: no cover
    unittest.main()
