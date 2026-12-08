"""The live swarm dashboard as a local web page (issue #240, slice 1).

What these pin: the JSON the page polls is rendered from fixed records with nothing invented
(a bot that stopped beating is ``down``, an unreported number is ``null`` and not a zero), no
identifier beyond aliases reaches the wire, the page is self-contained and follows the
system's light or dark preference, and the server is read-only and bound to the loopback.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import io
import json
import re
import shutil
import socket
import tempfile
import time
import unittest
from pathlib import Path
import urllib.error
import urllib.request
from typing import Any, Dict, Optional, Tuple
from unittest import mock
from urllib.parse import urlencode, urlsplit

from swarmly.state import keys as K
from swarmly.state.records import (AgentInTopic, Assignment, Binding, Link, Profile, Topic)
from swarmly.telegram import webui
from swarmly.telegram.config import ChannelLimits
from swarmly.telegram.rounds import RoundState
from swarmly.telegram.snapshot import BUSY, DOWN, FROZEN, IDLE, PAUSED, STUCK, Snapshot

NOW = 1_700_000_000.0

#: The fixed registry records the panel is built from (two topics, one stalled, one due).
CHAT = -1001234567890123
THREAD = 19286
OTHER = 4242
SECRET_PATH = r"C:\Users\exampleuser\swarm\notes.md"
TASK_REF = "T-19286-7"


def iso(at: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(at))


class FakeStore:
    """A stand-in for the shared state store: just ``ready``, ``keys`` and ``read``."""

    def __init__(self, data: Dict[str, Any], *, ready: bool = True) -> None:
        self.data = dict(data)
        self.ready = ready

    def keys(self, prefix: str = "") -> list:
        return sorted(key for key in self.data if key.startswith(prefix))

    def read(self, key: str) -> Optional[Dict[str, Any]]:
        return self.data.get(key)


def records(*, phase_at: float = NOW - 3600, last_activity: Optional[str] = None,
            max_turns: int = 50, max_age_hours: Optional[float] = None) -> Dict[str, Any]:
    """Two open topics: a stalled item, closed work, a local path, a task ref, a due binding."""
    def work(link_id: str, ref: str, kind: str, phase: str, at: float,
             status: str = "open") -> Link:
        return Link(id=link_id, provider="github", kind=kind, ref=ref, role="work", title=ref,
                    added_by="Claudebot", added_at=iso(NOW - 7200), status=status, phase=phase,
                    phase_at=iso(at), assignees=[
                        Assignment(agent="DeepSeek", role="developer", assigned_by="Claudebot",
                                   assigned_at=iso(NOW - 7200))])

    dashboard = Topic(
        topic_id=THREAD, chat_id=CHAT, title="Dashboard", status="open", opened_by="Claudebot",
        opened_at=iso(NOW - 86400), last_activity=(iso(NOW - 60) if last_activity is None
                                                   else last_activity),
        links=[work("L1", "#332", "issue", "review", phase_at),
               Link(id="L2", provider="github", kind="issue",
                    ref="https://github.com/eeftychiou/swarmly/issues/240", role="reference",
                    title="#240", added_by="Claudebot", added_at=iso(NOW - 7200)),
               Link(id="L3", provider="local", kind="file", ref=SECRET_PATH, role="reference",
                    title="UX notes", added_by="admin", added_at=iso(NOW - 7200)),
               work("L4", "#300", "issue", "done", NOW - 7200, status="closed"),
               Link(id="L5", provider="topic", kind="task", ref=TASK_REF, role="reference",
                    title="A task", added_by="admin", added_at=iso(NOW - 7200))],
        agents={"Claudebot": Binding(role="coordinator", runtime="claude", model="opus",
                                     effort="high", linked_by="transport",
                                     linked_at=iso(NOW - 7200)),
                "DeepSeek": Binding(role="developer", runtime="reasonix", model="deepseek",
                                    effort="low", linked_by="Claudebot",
                                    linked_at=iso(NOW - 7200))})
    registry = Topic(
        topic_id=OTHER, chat_id=CHAT, title="Registry", status="open", opened_by="Claudebot",
        opened_at=iso(NOW - 86400), last_activity=iso(NOW - 7200),
        links=[work("L1", "#335", "pr", "development", NOW - 60)])
    closed = Topic(topic_id=999, chat_id=CHAT, title="Closed work", status="closed",
                   opened_by="Claudebot", opened_at=iso(NOW - 86400),
                   last_activity=iso(NOW - 60))
    session = AgentInTopic(session_id="20261025-deepseek", started_at=iso(NOW - 3600),
                           turns=7, rotations=1)
    profile = Profile(alias="DeepSeek", handle="@DeepSeek_dd_bot", runtime="reasonix",
                      default_model="deepseek", max_turns=max_turns,
                      max_age_hours=max_age_hours)
    return {
        K.topic(THREAD): dashboard.to_dict(),
        K.topic(OTHER): registry.to_dict(),
        K.topic(999): closed.to_dict(),
        K.topic_agent(THREAD, "DeepSeek"): session.to_dict(),
        K.agent("DeepSeek", "profile"): profile.to_dict(),
    }


def snap(alias: str, state: str = IDLE, **fields: Any) -> Snapshot:
    base: Dict[str, Any] = dict(alias=alias, state=state, since=NOW - 300, at=NOW - 5,
                                every=60.0, topic="tg-307", model="deepseek", effort="high",
                                rev="8ffe1d6")
    base.update(fields)
    return Snapshot(**base)


def usage(**fields: Any) -> Dict[str, Any]:
    base: Dict[str, Any] = dict(turns=4, tokens_in=1200, tokens_out=340, tokens_in_known=4,
                                tokens_out_known=4, cost_usd=0.42, cost_known=4,
                                quota_left=90000, quota_resets_at=NOW + 3600)
    base.update(fields)
    return base


def state(**items: Any) -> RoundState:
    round_state = RoundState(round="237", status="ok", term=4)
    round_state.items = dict(items)
    round_state.order = list(items)
    return round_state


class Row:
    """A stand-in for one owed row (#162): only the fields the page reads."""

    def __init__(self, **fields: Any) -> None:
        self.kind = "review"
        self.item = "#241"
        self.debtor = "Reasonix"
        self.owes = "a verdict on 8ffe1d6"
        self.waiting_on = "DeepSeek"
        self.head = "8ffe1d6aaaa"
        self.topic = "tg-10134"
        self.flag = ""
        self.stalls = 1
        self.created_at = NOW - 1800
        self.deadline = NOW + 600
        for name, value in fields.items():
            setattr(self, name, value)


class TestTheState(unittest.TestCase):
    def rendered(self, **fields: Any) -> Dict[str, Any]:
        base: Dict[str, Any] = dict(
            now=NOW,
            snapshots=[snap("Claude", BUSY, since=NOW - 180, term=4, lease_ends=NOW + 600),
                       snap("DeepSeek", IDLE, since=NOW - 720),
                       snap("Codex", PAUSED, since=NOW - 3600),
                       snap("Reasonix", STUCK, since=NOW - 700, turn_elapsed=700,
                            turn_timeout=600),
                       snap("Hermes", DOWN)],
            usage={"Claude": usage(turns=9, tokens_in=15_000_000, tokens_out=4_000_000,
                                   tokens_in_known=9, tokens_out_known=9,
                                   cost_usd=22.33, cost_known=9),
                   "DeepSeek": usage(turns=4, tokens_in=900, tokens_out=None,
                                     tokens_in_known=4, tokens_out_known=0,
                                     cost_usd=0.42, cost_known=4)},
            roles={"Claude": "coordinator", "Reasonix": "reviewer", "DeepSeek": "developer"},
        )
        base.update(fields)
        return webui.watch_state(**base)

    def test_one_card_per_bot_in_alias_order_with_every_state(self):
        rendered = self.rendered()
        self.assertEqual([bot["alias"] for bot in rendered["bots"]],
                         ["Claude", "Codex", "DeepSeek", "Hermes", "Reasonix"])
        badges = {bot["alias"]: bot["badge"] for bot in rendered["bots"]}
        self.assertEqual(badges, {"Claude": "working", "Codex": "paused", "DeepSeek": "idle",
                                  "Hermes": "down", "Reasonix": "stuck"})

    def test_every_state_has_its_own_badge_and_a_frozen_bot_reads_as_frozen(self):
        self.assertEqual(webui.BADGES, {BUSY: "working", IDLE: "idle", PAUSED: "paused",
                                        FROZEN: "frozen", STUCK: "stuck", DOWN: "down"})
        rendered = self.rendered(snapshots=[snap("Antigravity", FROZEN, since=NOW - 5400)])
        self.assertEqual(rendered["bots"][0]["badge"], "frozen")
        self.assertEqual(rendered["bots"][0]["since"], 5400.0)

    def test_a_working_bot_says_the_topic_and_how_long_the_turn_has_run(self):
        claude = self.rendered()["bots"][0]
        self.assertEqual(claude["topic"], "tg-307")
        self.assertEqual(claude["turn_seconds"], 0.0)          # no turn in flight in the record
        reasonix = [bot for bot in self.rendered()["bots"] if bot["alias"] == "Reasonix"][0]
        self.assertEqual(reasonix["turn_seconds"], 700.0)
        self.assertEqual(reasonix["turn_timeout"], 600.0)

    def test_a_bot_that_stopped_beating_is_down_whatever_it_last_said(self):
        rendered = self.rendered(snapshots=[snap("Hermes", BUSY, at=NOW - 600)])
        self.assertEqual(rendered["bots"][0]["badge"], "down")
        self.assertEqual(rendered["bots"][0]["since"], 600.0)   # how long it has been quiet

    def test_a_number_nobody_reported_is_null_and_never_a_zero(self):
        hermes = [bot for bot in self.rendered()["bots"] if bot["alias"] == "Hermes"][0]
        for field in ("turns", "tokens_in", "tokens_out", "cost"):
            self.assertIsNone(hermes[field], field)
        deepseek = [bot for bot in self.rendered()["bots"] if bot["alias"] == "DeepSeek"][0]
        self.assertEqual(deepseek["tokens_in"], 900)
        self.assertIsNone(deepseek["tokens_out"])              # never a made-up zero
        self.assertEqual(deepseek["cost"], 0.42)

    def test_the_swarm_total_says_how_many_bots_reported(self):
        total = self.rendered()["total"]
        self.assertEqual(total["bots"], 5)
        self.assertEqual(total["turns"], 13)                    # 9 + 4, the rest unknown
        self.assertEqual(total["tokens_in"], 15_000_900)
        self.assertEqual(total["reported_turns"], 2)
        self.assertEqual(total["tokens_out"], 4_000_000)        # one side, as reported

    def test_the_strip_carries_the_lease_and_the_round(self):
        rendered = self.rendered(coordinator="Claude", round_state=state(**{
            "241": {"state": "merged", "owner": "DeepSeek", "pr": 254},
            "240": {"state": "open", "owner": "DeepSeek", "pr": ""},
        }))
        self.assertEqual(rendered["coordinator"], "Claude")
        self.assertEqual(rendered["lease"]["term"], None)       # no lease record in this call
        self.assertEqual(rendered["round"]["name"], "237")
        self.assertEqual((rendered["round"]["done"], rendered["round"]["total"]), (1, 2))

    def test_the_live_lease_wins_over_a_name_the_caller_remembers(self):
        class Lease:
            holder, term, expires_at, status = "Claude", 4, NOW + 600, "ok"
        rendered = self.rendered(coordinator="Reasonix", lease=Lease())
        self.assertEqual(rendered["coordinator"], "Claude")      # the folded lease, not the name
        self.assertEqual(rendered["lease"]["holder"], "Claude")
        self.assertEqual(rendered["lease"]["expires_in"], 600.0)

    def test_the_open_debts_say_who_owes_what_and_for_how_long(self):
        owed = self.rendered(owed=[Row(), Row(item="", owes="an answer")])["owed"]
        self.assertEqual(owed[0]["debtor"], "Reasonix")
        self.assertEqual(owed[0]["item"], "#241")
        self.assertEqual(owed[0]["head"], "8ffe1d6")
        self.assertEqual(owed[0]["open_seconds"], 1800.0)
        self.assertEqual(owed[0]["due_in"], 600.0)
        self.assertIsNone(owed[1]["item"])


class TestNoLeaks(unittest.TestCase):
    def payload(self) -> str:
        rendered = webui.watch_state(
            now=NOW,
            snapshots=[snap("DeepSeek")],
            usage={"DeepSeek": usage(chat_id=-1001234567890, thread_id=1336,
                                     token="123456:AAH-secret",
                                     path=r"C:\Users\exampleuser\secret")},
            roles={"DeepSeek": "developer"},
            coordinator="DeepSeek",
            round_state=state(**{"241": {"state": "open", "owner": "DeepSeek",
                                         "chat_id": -1001234567890123, "pr": 254,
                                         "token": "123456:AAH-secret"}}),
            owed=[Row(chat_id=-1001234567890123, thread_id=1336)])
        return json.dumps(rendered, sort_keys=True)

    def test_the_json_carries_no_identifier_beyond_aliases(self):
        payload = self.payload()
        for secret in ("1001234567890123", "1001234567890", "1336", "123456:AAH",
                       "C:\\\\Users", "exampleuser"):
            self.assertNotIn(secret, payload)

    def test_the_page_carries_no_identifier_either(self):
        page = webui.page_html(title="Swarm")
        for secret in ("1001234567890", "123456:AAH", "exampleuser"):
            self.assertNotIn(secret, page)

    def test_a_record_cannot_carry_a_chat_id_in_the_first_place(self):
        with self.assertRaises(TypeError):
            Snapshot(alias="DeepSeek", state=IDLE, chat_id=-1001234567890)


class TestThePage(unittest.TestCase):
    def page(self) -> str:
        return webui.page_html(title="Swarm <test>")

    def test_it_fetches_nothing_from_anywhere_else(self):
        page = self.page()
        for marker in ("http://", "https://", "//cdn", "<script src", "<link rel=\"stylesheet\""):
            self.assertNotIn(marker, page)

    def test_it_follows_the_system_light_and_dark_and_fits_a_phone(self):
        page = self.page()
        self.assertIn("prefers-color-scheme: dark", page)
        self.assertIn('name="viewport"', page)
        self.assertIn("width=device-width", page)

    def test_it_polls_the_state_endpoint_on_its_own(self):
        page = self.page()
        self.assertIn(webui.STATE_PATH, page)
        self.assertIn("setInterval(tick,", page)
        self.assertIn('cache: "no-store"', page)

    def test_the_title_is_escaped(self):
        self.assertIn("Swarm &lt;test&gt;", self.page())


class TestTheServer(unittest.TestCase):
    def server(self, provider: Any = None) -> webui.DashboardServer:
        payload = {"bots": [{"alias": "Claude", "badge": "working"}], "at": NOW}
        return webui.DashboardServer(provider or (lambda: payload), port=0)

    def get(self, url: str) -> Any:
        with urllib.request.urlopen(url, timeout=5) as response:
            return response.status, response.read()

    def test_the_page_and_the_state_are_served_on_the_loopback(self):
        server = self.server()
        try:
            url = server.start()
            self.assertTrue(url.startswith("http://127.0.0.1:"), url)
            status, body = self.get(url)
            self.assertEqual(status, 200)
            self.assertIn(b"<html", body)
            self.assertIn(b"Swarm", body)
            status, body = self.get(url.rstrip("/") + webui.STATE_PATH)
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body)["bots"][0]["alias"], "Claude")
        finally:
            server.stop()
        self.assertFalse(server.running)

    def test_anything_else_is_a_404(self):
        server = self.server()
        try:
            url = server.start()
            with self.assertRaises(urllib.error.HTTPError) as caught:
                self.get(url.rstrip("/") + "/etc/passwd")
            self.assertEqual(caught.exception.code, 404)
        finally:
            server.stop()

    def test_a_write_is_refused_because_the_page_is_read_only(self):
        server = self.server()
        try:
            url = server.start()
            request = urllib.request.Request(url.rstrip("/") + webui.STATE_PATH,
                                             data=b'{"pause":"all"}', method="POST")
            with self.assertRaises(urllib.error.HTTPError) as caught:
                self.get(request)
            self.assertEqual(caught.exception.code, 405)
        finally:
            server.stop()

    def test_a_provider_that_fails_is_a_503_not_a_traceback(self):
        def broken() -> Any:
            raise RuntimeError("state is unreadable")
        server = self.server(broken)
        try:
            url = server.start()
            with self.assertRaises(urllib.error.HTTPError) as caught:
                self.get(url.rstrip("/") + webui.STATE_PATH)
            self.assertEqual(caught.exception.code, 503)
            self.assertNotIn(b"Traceback", caught.exception.read())
        finally:
            server.stop()

    def test_starting_twice_keeps_one_server_and_one_port(self):
        server = self.server()
        try:
            first = server.start()
            self.assertEqual(server.start(), first)
            self.assertTrue(server.running)
        finally:
            server.stop()


class TestTheTopicsPanel(unittest.TestCase):
    """#332: one card per open topic, read from the store's registry and nothing else."""

    def store(self, *, ready: bool = True) -> Any:
        return FakeStore(records(), ready=ready)

    def panel(self, **fields: Any) -> Dict[str, Any]:
        base: Dict[str, Any] = dict(now=NOW, store=self.store(),
                                    drift={(THREAD, "deepseek"): {"score": 6, "hard": 1}})
        base.update(fields)
        return webui.registry_panel(**base)

    def test_one_card_per_open_topic_with_its_links_status_phase_and_assignees(self):
        cards = self.panel()["topics"]
        self.assertEqual([card["topic"] for card in cards], ["Dashboard", "Registry"])
        dashboard = cards[0]
        self.assertEqual([link["id"] for link in dashboard["links"]],
                         ["L1", "L2", "L3", "L4", "L5"])
        work = dashboard["links"][0]
        self.assertEqual((work["ref"], work["status"], work["phase"]),
                         ("#332", "open", "review"))
        self.assertEqual(work["assignees"], [{"agent": "DeepSeek", "as": "developer"}])
        self.assertEqual(cards[1]["links"][0]["phase"], "development")

    def test_most_recently_active_topic_comes_first(self):
        topics = self.panel()["topics"]
        self.assertLess(topics[0]["updated"], topics[1]["updated"])
        self.assertEqual(topics[0]["updated"], 60.0)
        # A topic that never said when it was active goes last, and is not made a zero.
        records_quiet = records(last_activity="")
        cards = webui.registry_panel(now=NOW, store=FakeStore(records_quiet))["topics"]
        self.assertEqual(cards[-1]["topic"], "Dashboard")
        self.assertIsNone(cards[-1]["updated"])

    def test_an_item_with_no_phase_change_past_the_nudge_threshold_is_stalled(self):
        self.assertEqual(webui.STALL_SECONDS, ChannelLimits().stall_minutes * 60.0)
        cards = self.panel()["topics"]
        self.assertTrue(cards[0]["links"][0]["stalled"])       # review, an hour ago
        self.assertFalse(cards[1]["links"][0]["stalled"])      # development, a minute ago
        self.assertTrue(cards[0]["stalled"])
        self.assertFalse(cards[1]["stalled"])
        self.assertFalse(cards[0]["links"][1].get("stalled"))   # a reference has no phase

    def test_closed_work_reads_closed_and_is_never_stalled(self):
        closed = self.panel()["topics"][0]["links"][3]
        self.assertEqual((closed["status"], closed["phase"]), ("closed", "done"))
        self.assertFalse(closed["stalled"])

    def test_a_task_ref_withholds_its_thread_id_and_a_local_ref_its_path(self):
        links = self.panel()["topics"][0]["links"]
        task = links[4]
        self.assertIsNone(task["ref"])                     # T-<thread>-<n> carries a thread id
        self.assertEqual((task["role"], task["name"]), ("reference", "A task"))
        self.assertIsNone(links[2]["ref"])                 # a local ref is a path
        self.assertEqual(links[2]["name"], "UX notes")

    def test_a_phase_change_clears_the_stall(self):
        fresh = records(phase_at=NOW - 60)
        cards = webui.registry_panel(now=NOW, store=FakeStore(fresh))["topics"]
        self.assertFalse(cards[0]["links"][0]["stalled"])

    def test_the_ladder_turned_off_flags_nothing_from_age(self):
        cards = webui.registry_panel(now=NOW, store=FakeStore(records()),
                                     stall_seconds=float("inf"))["topics"]
        self.assertFalse(cards[0]["links"][0]["stalled"])

    def test_a_binding_due_for_rotation_says_why(self):
        bindings = {b["agent"]: b for b in self.panel()["topics"][0]["bindings"]}
        self.assertEqual(bindings["DeepSeek"]["turns"], 7)
        self.assertEqual(bindings["DeepSeek"]["rotations"], 1)
        self.assertEqual(bindings["DeepSeek"]["drift"], 6)
        self.assertEqual(bindings["DeepSeek"]["rotation_due"], "drift")
        # No session record yet: unknown, never a zero, and never a made-up rotation.
        self.assertIsNone(bindings["Claudebot"]["turns"])
        self.assertIsNone(bindings["Claudebot"]["drift"])
        self.assertIsNone(bindings["Claudebot"]["rotation_due"])

    def test_a_profiles_turn_limit_also_makes_a_rotation_due(self):
        asked = records(max_turns=5)
        cards = webui.registry_panel(now=NOW, store=FakeStore(asked))["topics"]
        binding = [b for b in cards[0]["bindings"] if b["agent"] == "DeepSeek"][0]
        self.assertEqual(binding["rotation_due"], "turns")

    def test_a_profiles_age_limit_also_makes_a_rotation_due(self):
        # The session started an hour ago; half an hour of age is the limit (QA, #337).
        old = records(max_age_hours=0.5)
        cards = webui.registry_panel(now=NOW, store=FakeStore(old))["topics"]
        binding = [b for b in cards[0]["bindings"] if b["agent"] == "DeepSeek"][0]
        self.assertEqual(binding["session_age"], 3600.0)
        self.assertEqual(binding["rotation_due"], "age")
        # A limit the session has not reached trips nothing, and drift outranks both.
        young = records(max_age_hours=4)
        cards = webui.registry_panel(now=NOW, store=FakeStore(young))["topics"]
        self.assertIsNone(cards[0]["bindings"][1]["rotation_due"])
        cards = webui.registry_panel(now=NOW, store=FakeStore(old),
                                     drift={(THREAD, "deepseek"): {"score": 6, "hard": 0}}
                                     )["topics"]
        self.assertEqual(cards[0]["bindings"][1]["rotation_due"], "drift")

    def test_a_store_that_is_not_ready_says_not_ready_and_not_an_empty_panel(self):
        self.assertEqual(self.panel(store=self.store(ready=False)),
                         {"ready": False, "topics": []})
        self.assertEqual(self.panel(store=None), {"ready": False, "topics": []})

    def test_only_aliases_names_and_refs_reach_the_wire(self):
        payload = json.dumps(self.panel(), sort_keys=True)
        for secret in (str(CHAT), str(THREAD), str(OTHER), "Users", "notes.md", "C:\\\\",
                       TASK_REF):
            self.assertNotIn(secret, payload)
        for kept in ("Dashboard", "Registry", "#332", "#335", "DeepSeek", "UX notes"):
            self.assertIn(kept, payload)

    def test_the_state_carries_the_panel(self):
        rendered = webui.watch_state(now=NOW, registry=self.panel())
        self.assertTrue(rendered["registry"]["ready"])
        self.assertEqual(len(rendered["registry"]["topics"]), 2)
        self.assertIsNone(webui.watch_state(now=NOW)["registry"])

    def test_the_page_shows_the_panel_and_says_so_when_it_is_not_ready(self):
        page = webui.page_html(title="Swarm")
        for marker in ('id="topics"', "topicCard(", "registry not ready", "no open topics yet",
                       "rotation due"):
            self.assertIn(marker, page)
        # The card paints a work item's status and kind beside its phase: closed work must
        # not read as open (review, #337).
        self.assertIn('if (link.status) line.append(el("span", "badge "', page)
        self.assertIn('if (link.kind) line.append(el("span", "sub", link.kind))', page)
        rendered = webui.watch_state(now=NOW, registry={"ready": False, "topics": []})
        self.assertFalse(rendered["registry"]["ready"])


class TestTheLeaseHoldersTransportServesIt(unittest.TestCase):
    """#240: the page belongs to the lease holder, like the pin -- and closes with the lease."""

    def channel(self, **web: Any) -> Any:
        from tests.test_telegram_channel import make_channel, make_config
        return make_channel(make_config(web=dict({"enabled": True, "port": 0}, **web)))

    def test_no_web_section_or_a_disabled_one_opens_no_port(self):
        from tests.test_telegram_channel import make_channel, make_config
        for config in (make_config(), make_config(web={"enabled": False})):
            channel = make_channel(config)
            self.assertEqual(channel._sync_web_dashboard(), "off")
            self.assertIsNone(getattr(channel, "_web_server", None))

    def test_a_non_holder_binds_when_named_coordinator_is_absent_or_down(self):
        """A non-holder with web.enabled binds immediately when no primary is up."""
        channel = self.channel()
        channel.is_coordinator = lambda now=None: False
        channel.current_coordinator = lambda now=None: "Reasonix"
        said = channel._sync_web_dashboard()
        try:
            self.assertTrue(said.startswith("serving http://127.0.0.1:"), said)
            self.assertIsNotNone(channel._web_server)
            self.assertTrue(channel._web_server.running)
        finally:
            if getattr(channel, "_web_server", None) is not None:
                channel._web_server.stop()

    def test_a_running_server_stays_up_when_the_lease_moves_and_frees_only_when_disabled(self):
        """Losing the lease does not stop the page; disabling web frees the port for a peer."""
        probe = socket.socket()
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
        probe.close()
        old = self.channel(port=port)
        old.is_coordinator = lambda now=None: True
        self.assertTrue(old._sync_web_dashboard().startswith("serving http://127.0.0.1:"))
        self.assertEqual(old._web_server.port, port)
        try:
            old.is_coordinator = lambda now=None: False
            still = old._sync_web_dashboard()
            self.assertTrue(still.startswith("serving http://127.0.0.1:"), still)
            self.assertIsNotNone(old._web_server)
            self.assertTrue(old._web_server.running)
            old.web_settings = lambda: None
            self.assertEqual(old._sync_web_dashboard(), "stopped: web dashboard is off")
            self.assertIsNone(old._web_server)
            new = self.channel(port=port)
            new.is_coordinator = lambda now=None: True
            said = new._sync_web_dashboard()
            try:
                self.assertTrue(said.startswith("serving http://127.0.0.1:"), said)
                self.assertEqual(new._web_server.port, port)
            finally:
                new._web_server.stop()
        finally:
            if getattr(old, "_web_server", None) is not None:
                old._web_server.stop()

    def test_the_server_stays_running_on_repeat_beats_and_only_stops_when_disabled(self):
        channel = self.channel()
        channel.is_coordinator = lambda now=None: True
        said = channel._sync_web_dashboard()
        try:
            self.assertTrue(said.startswith("serving http://127.0.0.1:"), said)
            self.assertTrue(channel._web_server.running)
            channel.is_coordinator = lambda now=None: False
            self.assertTrue(channel._sync_web_dashboard().startswith("serving"))
        finally:
            channel.web_settings = lambda: None
            self.assertEqual(channel._sync_web_dashboard(), "stopped: web dashboard is off")
        self.assertIsNone(channel._web_server)

    def test_a_port_it_cannot_bind_is_retried_quietly(self):
        channel = self.channel()
        channel.is_coordinator = lambda now=None: True
        tries: list = []

        def refuse(self: Any) -> str:
            tries.append(1)
            raise OSError("port busy")

        original = webui.DashboardServer.start
        webui.DashboardServer.start = refuse
        try:
            self.assertTrue(channel._sync_web_dashboard().startswith("failed"))
            self.assertIn("waiting to retry", channel._sync_web_dashboard())
            self.assertEqual(len(tries), 1)
        finally:
            webui.DashboardServer.start = original

    def test_the_page_reads_this_bots_own_records_and_no_identifier(self):
        channel = self.channel()
        rendered = json.dumps(channel.web_state(), sort_keys=True)
        self.assertIn("Hermes", rendered)                  # its own alias
        from tests.test_telegram_channel import GROUP
        self.assertNotIn(str(GROUP), rendered)
        self.assertNotIn("TEST", rendered)                 # the bot token never reaches a page

    def test_the_read_views_come_from_the_transports_own_records(self):
        channel = self.channel()
        rendered = channel.web_state()
        self.assertTrue(rendered["roster"]["ready"])
        self.assertEqual([bot["alias"] for bot in rendered["roster"]["bots"]], ["Hermes"])
        self.assertTrue(rendered["settings"]["bots"])
        self.assertEqual(rendered["store"]["backend"], "off")      # no state.backend here
        self.assertIsNone(rendered["store"]["ready"])
        self.assertTrue(rendered["drift"]["ready"])                 # its own ledger
        self.assertIsNone(channel.web_memory())                     # no state folder
        self.assertNotIn("memory-", json.dumps(rendered))

    def test_the_topics_panel_says_not_ready_without_a_store_then_follows_a_phase_change(self):
        from tests.test_telegram_channel import GROUP
        channel = self.channel()
        self.assertFalse(channel.web_state()["registry"]["ready"])
        channel.state_link.store = FakeStore(records())
        panel = channel.web_state()["registry"]
        self.assertTrue(panel["ready"])
        self.assertEqual(panel["topics"][0]["links"][0]["phase"], "review")
        moved = Topic.from_dict(records()[K.topic(THREAD)])
        moved.links[0].phase = "qa"
        channel.state_link.store.data[K.topic(THREAD)] = moved.to_dict()
        # One refresh later the page has it: the panel is read per request, never cached.
        panel = channel.web_state()["registry"]
        self.assertEqual(panel["topics"][0]["links"][0]["phase"], "qa")
        self.assertNotIn(str(GROUP), json.dumps(panel))
        # The threshold is the stall ladder's own, and 0 (the ladder off) flags nothing.
        self.assertEqual(channel.registry_stall_seconds(), 30 * 60.0)
        from tests.test_telegram_channel import make_channel, make_config
        off = make_channel(make_config(limits={"stall_minutes": 0}))
        self.assertEqual(off.registry_stall_seconds(), float("inf"))
        off.state_link.store = FakeStore(records())
        self.assertFalse(off.web_state()["registry"]["topics"][0]["links"][0]["stalled"])



class TestThePortIsExclusive(unittest.TestCase):
    """#510: one process per host holds ``web.port``, so the tunnel cannot reach a stranger.

    ``ThreadingHTTPServer`` ships ``allow_reuse_address = True``, and on Windows ``SO_REUSEADDR``
    lets a second process bind a port that is already listening -- the OS then picks which
    socket answers. Four transports on one host all bound ``127.0.0.1:8787`` that way, and
    requests reached a non-holder's pointer page. The bind is exclusive now.
    """

    def test_a_second_server_on_a_bound_port_does_not_start(self):
        first = webui.DashboardServer(lambda: {"ok": True}, port=0)
        url = first.start()
        second = webui.DashboardServer(lambda: {"ok": True}, port=first.port)
        try:
            with self.assertRaises(OSError):
                second.start()
            self.assertFalse(second.running)
            # The real page is still the one answering: the refused bind changed nothing.
            with urllib.request.urlopen(url + webui.STATE_PATH.lstrip("/")) as response:
                self.assertEqual(response.status, 200)
        finally:
            second.stop()
            first.stop()

    def test_the_bind_does_not_ask_the_os_to_share_the_port(self):
        """The reason the outage happened, pinned: no ``SO_REUSEADDR`` where it means sharing."""
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):          # Windows: exclusive, said outright
            self.assertFalse(webui._ExclusiveHTTPServer.allow_reuse_address)
        else:                                              # POSIX: only shortens TIME_WAIT
            self.assertTrue(webui._ExclusiveHTTPServer.allow_reuse_address)

    @unittest.skipUnless(hasattr(socket, "SO_EXCLUSIVEADDRUSE"),
                         "SO_EXCLUSIVEADDRUSE exists on Windows only")
    def test_the_windows_socket_is_bound_exclusively(self):
        server = webui.DashboardServer(lambda: {"ok": True}, port=0)
        try:
            server.start()
            sock = server._httpd.socket
            self.assertEqual(sock.getsockopt(socket.SOL_SOCKET,
                                             socket.SO_EXCLUSIVEADDRUSE), 1)
            self.assertEqual(sock.getsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR), 0)
        finally:
            server.stop()


class TestCheckWarnsOnADuplicatePort(unittest.TestCase):
    """#510: `check` says when a peer advertises the port this config names.

    Its source is the presence table the transport already keeps in its own state folder:
    every pulse now carries ``web.port``, so a duplicate on one host is visible without
    reading another bot's ``config.yaml``.
    """

    def run_check(self, config: Any) -> Tuple[int, str]:
        from swarmly.telegram import cli
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = asyncio.run(cli._check(config))
        return code, out.getvalue()

    def config(self, **web: Any) -> Any:
        from tests.test_telegram_channel import make_config
        home = tempfile.mkdtemp(prefix="swarm-web-port-")
        self.addCleanup(shutil.rmtree, home, True)
        config = make_config(web=dict({"enabled": True, "port": 8787}, **web),
                             state={"dir": home}, bus={"enabled": False})
        # `check` reads a config that came from a file, and `_state_file` needs to know where;
        # this is the one thing the fixture has to add.
        config.source_path = Path(home) / "config.yaml"
        return config

    def save_presence(self, config: Any, *peers: Tuple[str, Optional[Any]]) -> None:
        from swarmly.telegram.channel import _state_file
        path = _state_file(config, "presence")
        path.parent.mkdir(parents=True, exist_ok=True)
        records = {}
        for alias, port in peers:
            web = {"public_host": "", "bot_username": alias.lower() + "_bot"}
            if port is not None:
                web["port"] = port
            records[alias] = {"alias": alias, "last_seen": NOW, "snapshot": {"at": NOW,
                                                                           "web": web}}
        path.write_text(json.dumps({"saved_at": NOW, "peers": records}), encoding="utf-8")

    def test_a_peer_on_the_same_port_is_a_note_naming_it(self):
        config = self.config()
        self.save_presence(config, ("Codex", 8787), ("Antigravity", 8788))
        code, printed = self.run_check(config)
        self.assertIn("web dashboard   : loopback port 8787, also named by Codex", printed)
        self.assertIn("NOTES:", printed)
        self.assertIn("only the bot holding the lease binds it", printed)
        self.assertNotIn("Antigravity", printed.split("NOTES:")[1])   # 8788 is its own port
        self.assertEqual(code, 0)                    # a note, not a problem: check still passes

    def test_a_peer_on_another_port_is_no_note(self):
        config = self.config()
        self.save_presence(config, ("Codex", 8788))
        _, printed = self.run_check(config)
        self.assertIn("web dashboard   : loopback port 8787", printed)
        self.assertNotIn("NOTES:", printed)

    def test_a_peer_on_an_older_rev_advertises_no_port_and_is_no_note(self):
        config = self.config()
        self.save_presence(config, ("Codex", None))
        _, printed = self.run_check(config)
        self.assertNotIn("NOTES:", printed)

    def test_no_web_section_reads_no_presence_and_says_nothing(self):
        from tests.test_telegram_channel import make_config
        config = make_config()
        code, printed = self.run_check(config)
        self.assertNotIn("web dashboard", printed)
        self.assertEqual(code, 0)


ADMIN_ID = 424242
TOKEN = "123456:TEST-TOKEN"

def init_data(*, token: str = TOKEN, admin: int = ADMIN_ID, auth_date: float = NOW,
              hash_override: str = "", **extra: Any) -> str:
    """A Telegram Mini App ``initData`` string, signed the way Telegram signs one.

    Written from Telegram's Web App docs, not from ``webui.verify_init_data``: ``key`` is
    ``HMAC-SHA256("WebAppData", bot_token)`` and the hash is ``HMAC-SHA256(key, sorted
    ``k=v`` lines joined by newlines)``. The signer here and the checker there agreeing is
    therefore two readings of the spec, not one function checking itself (review, #258).
    """
    fields = {"auth_date": str(int(auth_date)), "user": json.dumps({"id": admin}),
              "query_id": "AAH-test"}
    fields.update({key: str(value) for key, value in extra.items()})
    check = "\n".join(f"{key}={value}" for key, value in sorted(fields.items()))
    secret = hmac.new(b"WebAppData", token.encode("utf-8"), hashlib.sha256).digest()
    fields["hash"] = hash_override or hmac.new(secret, check.encode("utf-8"),
                                               hashlib.sha256).hexdigest()
    return urlencode(fields)


class TestWhoMayRead(unittest.TestCase):
    """#240 slice 2: the Mini App's ``Host`` and ``initData`` rules (review, #256)."""

    def server(self, **fields: Any) -> Any:
        base: Dict[str, Any] = dict(provider=lambda: {"ok": True}, port=0)
        base.update(fields)
        return webui.DashboardServer(**base)

    def get(self, url: str, *, host: str = "", headers: Optional[Dict[str, str]] = None) -> Any:
        wanted = dict(headers or {})
        if host:
            wanted["Host"] = host
        request = urllib.request.Request(url, headers=wanted)
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, response.read()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read()

    def test_a_host_the_operator_did_not_name_is_refused(self):
        """DNS rebinding: a page on a name pointing at 127.0.0.1 is same-origin with this one."""
        server = self.server()
        try:
            url = server.start() + webui.STATE_PATH.lstrip("/")
            self.assertEqual(self.get(url)[0], 200)                    # the loopback itself
            self.assertEqual(self.get(url, host="evil.example.com")[0], 404)
            self.assertEqual(self.get(url.replace(webui.STATE_PATH, "/"),
                                      host="evil.example.com")[0], 404)
        finally:
            server.stop()

    def test_the_configured_public_host_is_served_and_only_with_init_data(self):
        server = self.server(public_host="swarm.example.ts.net", bot_token=TOKEN,
                             admin_id=ADMIN_ID, init_max_age=300.0)
        try:
            url = server.start() + webui.STATE_PATH.lstrip("/")
            host = "swarm.example.ts.net"
            # The operator on the host itself keeps the plain local page (review, #258).
            self.assertEqual(self.get(url)[0], 200)
            self.assertEqual(self.get(url, host="localhost")[0], 200)
            self.assertEqual(self.get(url, host=host)[0], 403)         # no payload
            fresh = init_data(auth_date=time.time())
            self.assertEqual(self.get(url, host=host,
                                      headers={webui.INIT_HEADER: fresh})[0], 200)
            self.assertEqual(self.get(url, host=host,
                                      headers={webui.INIT_HEADER:
                                               init_data(hash_override="0" * 64)})[0], 403)
            stale = init_data(auth_date=time.time() - webui.READ_MAX_AGE - 60)
            self.assertEqual(self.get(url, host=host,
                                      headers={webui.INIT_HEADER: stale})[0], 403)
            self.assertEqual(self.get(url, host=host,
                                      headers={webui.INIT_HEADER:
                                               init_data(admin=99)})[0], 403)
            # The page itself is harmless without state, and is what a Mini App opens first.
            self.assertEqual(self.get(server.url, host=host)[0], 200)
        finally:
            server.stop()

    def test_init_data_checked_on_its_own(self):
        now = NOW
        ok, why = webui.verify_init_data(init_data(auth_date=now), bot_token=TOKEN,
                                         admin_id=ADMIN_ID, now=now)
        self.assertTrue(ok, why)
        for raw, reason in (
                ("", "nothing"),
                (init_data(token="999:OTHER", auth_date=now), "signed with another token"),
                (init_data(auth_date=now - 10_000), "replayed"),
                (init_data(auth_date=now + 3600), "dated in the future"),
                (init_data(admin=1, auth_date=now), "not the admin"),
                ("auth_date=%d&user=%%7B%%7D" % int(now), "no hash"),
        ):
            ok, _ = webui.verify_init_data(raw, bot_token=TOKEN, admin_id=ADMIN_ID, now=now)
            self.assertFalse(ok, reason)

    def test_no_token_or_no_admin_means_no_access(self):
        raw = init_data(auth_date=NOW)
        self.assertFalse(webui.verify_init_data(raw, bot_token="", admin_id=ADMIN_ID,
                                                now=NOW)[0])
        self.assertFalse(webui.verify_init_data(raw, bot_token=TOKEN, admin_id=0,
                                                now=NOW)[0])

    def test_a_dead_serve_thread_is_not_reported_as_running(self):
        server = self.server()
        try:
            server.start()
            self.assertTrue(server.running)
            server._thread.join(0)                      # pretend it died
            server._thread._target = lambda: None        # (the thread object itself is alive)
        finally:
            server.stop()
        self.assertFalse(server.running)


class TestTheTwoLoginWindows(unittest.TestCase):
    """#445: Telegram stamps ``initData`` once, so reads and writes get different windows.

    A page left open polls with the payload it was opened with. Reads must keep working for
    ``read_max_age``; writes keep the short ``init_max_age`` window. Every case here goes
    through the real HTTP server, not ``verify_init_data`` called directly.
    """

    TEN_MINUTES = 600.0

    def server(self, **fields: Any) -> Any:
        self.asked: list = []

        def handler(payload: Any) -> Any:
            self.asked.append(dict(payload))
            return {"ok": True, "verdict": "run", "text": "Pause done."}

        base: Dict[str, Any] = dict(provider=lambda: {"ok": True}, port=0,
                                    public_host="swarm.example.ts.net",
                                    bot_token=TOKEN, admin_id=ADMIN_ID, action=handler)
        base.update(fields)
        return webui.DashboardServer(**base)

    def read_state(self, server: Any, raw: str) -> Any:
        request = urllib.request.Request(server.start() + webui.STATE_PATH.lstrip("/"),
                                         headers={"Host": server.public_host,
                                                  webui.INIT_HEADER: raw})
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read() or b"{}")

    def write(self, server: Any, raw: str) -> Any:
        request = urllib.request.Request(
            server.start() + webui.ACTION_PATH.lstrip("/"),
            data=json.dumps({"action": "bot.pause"}).encode("utf-8"),
            headers={"Host": server.public_host, "Content-Type": "application/json",
                     webui.INIT_HEADER: raw}, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read() or b"{}")

    def test_a_ten_minute_old_login_still_reads_the_state(self):
        server = self.server()
        try:
            status, view = self.read_state(
                server, init_data(auth_date=time.time() - self.TEN_MINUTES))
            self.assertEqual(status, 200)
            # The admin flag is part of the read: the controls stay drawn as the admin's.
            self.assertIs(view["admin"], True)
        finally:
            server.stop()

    def test_the_same_ten_minute_old_login_cannot_write(self):
        server = self.server()
        try:
            status, answer = self.write(
                server, init_data(auth_date=time.time() - self.TEN_MINUTES))
            self.assertEqual(status, 403)
            self.assertEqual(answer["refused"], "expired")
            self.assertEqual(answer["text"], webui.EXPIRED_TEXT)
            self.assertEqual(self.asked, [])                  # nothing ran
        finally:
            server.stop()

    def test_a_read_older_than_the_read_window_is_refused_with_the_banner_text(self):
        server = self.server()
        try:
            status, answer = self.read_state(
                server, init_data(auth_date=time.time() - webui.READ_MAX_AGE - 60))
            self.assertEqual(status, 403)
            self.assertEqual(answer["refused"], "expired")
            self.assertEqual(answer["text"], webui.EXPIRED_TEXT)
        finally:
            server.stop()

    def test_the_page_carries_the_banner_and_shows_it_on_that_refusal(self):
        """The real entry point: the served page, not a mock, draws the expired banner."""
        server = self.server()
        try:
            url = server.start()
            with urllib.request.urlopen(url, timeout=5) as response:
                page = response.read().decode("utf-8")
        finally:
            server.stop()
        self.assertIn('id="expired" role="alert" hidden', page)
        self.assertIn(webui.EXPIRED_TEXT, page)
        self.assertIn('answer.refused === "expired"', page)
        self.assertIn("expiredBanner(answer.text)", page)
        # And it stops the poll: no refresh can bring a new login.
        self.assertIn("clearInterval(TIMER)", page)


class TestThePinnedCardsButton(unittest.TestCase):
    """#240 slice 2: a ``web_app`` button exists only when there is somewhere to open."""

    def channel(self, **web: Any) -> Any:
        from tests.test_telegram_channel import make_channel, make_config
        # Port 0: since #510 the bind is exclusive, so a test can no longer squat on the
        # operator's own 8787 while a real transport holds it.
        return make_channel(make_config(web=dict({"enabled": True, "port": 0}, **web)))

    def test_no_public_host_means_no_button_and_no_url(self):
        channel = self.channel()
        self.assertEqual(channel.mini_app_url(), "")
        for row in channel.control_markup():
            for button in row:
                self.assertNotIn("web_app", button)

    def test_enabled_bot_advertises_its_username_with_its_public_host(self):
        channel = self.channel(public_host="swarm.example.ts.net")
        web = channel.own_pulse(NOW).status["web"]
        self.assertEqual(web, {"public_host": "swarm.example.ts.net",
                               "bot_username": "HermesBot", "port": 0, "serving": False})
        said = channel._sync_web_dashboard()
        try:
            self.assertTrue(said.startswith("serving"), said)
            self.assertTrue(channel.own_pulse(NOW).status["web"]["serving"])
        finally:
            if getattr(channel, "_web_server", None) is not None:
                channel._web_server.stop()

    def test_a_disabled_section_draws_no_button_even_with_a_public_host(self):
        """A button that opens nothing is worse than no button (review, #258)."""
        from tests.test_telegram_channel import make_channel, make_config
        channel = make_channel(make_config(web={"enabled": False, "port": 8787,
                                                "public_host": "swarm.example.ts.net"}))
        self.assertEqual(channel.mini_app_url(), "")
        self.assertFalse(any("web_app" in button
                             for row in channel.control_markup() for button in row))

    def test_a_non_443_public_port_goes_in_the_host(self):
        channel = self.channel(public_host="swarm.example.ts.net:9443")
        self.assertEqual(channel.mini_app_url(),
                         "https://t.me/HermesBot?startapp=dashboard")

    def test_a_public_host_puts_the_button_first(self):
        channel = self.channel(public_host="swarm.example.ts.net")
        # The public name is served on 443 by the tunnel: web.port is the loopback *bind* port
        # and must not appear, or the button opens a dead address (review, #258).
        self.assertEqual(channel.mini_app_url(),
                         "https://t.me/HermesBot?startapp=dashboard")
        first = channel.control_markup()[0][0]
        self.assertEqual(first["text"], "Open dashboard")
        # The pinned card follows the holder's public address.
        self.assertNotIn("web_app", first)
        self.assertEqual(first["url"], "https://t.me/HermesBot?startapp=dashboard")
        # The controls are still there, below it.
        self.assertTrue(any("callback_data" in button
                            for row in channel.control_markup() for button in row))

    def test_a_public_host_makes_the_server_ask_for_init_data_and_allow_that_host(self):
        channel = self.channel(public_host="swarm.example.ts.net")
        channel.is_coordinator = lambda now=None: True
        said = channel._sync_web_dashboard()
        try:
            self.assertTrue(said.startswith("serving"), said)
            server = channel._web_server
            self.assertTrue(server.requires_init)
            self.assertIn("swarm.example.ts.net", server.hosts)
            self.assertIn("127.0.0.1", server.hosts)
        finally:
            channel._sync_web_dashboard()

    def test_the_button_uses_the_new_holders_host_from_its_pulse(self):
        from swarmly.telegram.presence import Pulse
        channel = self.channel(public_host="old.example.ts.net")
        channel.current_coordinator = lambda now=None: "Reasonix"
        channel.presence().note(Pulse(alias="Reasonix", at=NOW,
            status={"at": NOW, "web": {"public_host": "new.example.ts.net",
                                       "bot_username": "ReasonixBot"}}), seen_at=NOW)
        expected = "https://t.me/ReasonixBot?startapp=dashboard"
        self.assertEqual(channel.mini_app_link(), expected)
        self.assertEqual(channel.control_markup()[0][0]["url"], expected)

    def test_holder_username_falls_back_to_the_roster_handle(self):
        from swarmly.telegram.presence import Pulse
        channel = self.channel(public_host="old.example.ts.net")
        channel.current_coordinator = lambda now=None: "Reasonix"
        channel.bot_handle = lambda alias: "@RosterBot"
        channel.presence().note(Pulse(alias="Reasonix", at=NOW,
            status={"at": NOW, "web": {"public_host": "new.example.ts.net"}}), seen_at=NOW)
        self.assertEqual(channel.mini_app_link(), "https://t.me/RosterBot?startapp=dashboard")

    def test_holder_numeric_peer_id_is_not_used_as_a_telegram_handle(self):
        from swarmly.telegram.presence import Pulse
        channel = self.channel(public_host="old.example.ts.net")
        channel.current_coordinator = lambda now=None: "Reasonix"
        channel.bot_handle = lambda alias: "123456789"
        channel.presence().note(Pulse(alias="Reasonix", at=NOW,
            status={"at": NOW, "web": {"public_host": "new.example.ts.net",
                                       "bot_username": "123456789"}}), seen_at=NOW)
        self.assertEqual(channel.mini_app_link(), "")

    def test_a_taken_port_is_retried_on_an_interval_not_every_beat(self):
        """A bind that fails is one warning and a quiet minute, not one per heartbeat."""
        channel = self.channel(port=8787)
        channel.is_coordinator = lambda now=None: True
        tries: list = []

        def refuse(self: Any) -> str:
            tries.append(1)
            raise OSError("[WinError 10048] only one usage of each socket address")

        original = webui.DashboardServer.start
        webui.DashboardServer.start = refuse
        try:
            said = channel._sync_web_dashboard()
            self.assertTrue(said.startswith("failed"), said)
            self.assertIn("waiting to retry", channel._sync_web_dashboard())
            self.assertEqual(len(tries), 1)              # the beat after it did not try again
            self.assertIsNone(getattr(channel, "_web_server", None))
        finally:
            webui.DashboardServer.start = original

class TestTheLookAndLayout(unittest.TestCase):
    """#343: one shell (header, navigation, sections) and a design system behind it."""

    SECTIONS = ("swarm", "round", "topics", "usage", "settings", "drift", "state",
                "memory", "controls")

    def page(self) -> str:
        return webui.page_html(title="Swarm")

    def blocks(self) -> Tuple[str, str]:
        """The base token block and the ``prefers-color-scheme`` dark one."""
        palettes = self.palettes()
        return palettes[":root"], palettes["@media dark"]

    def palettes(self) -> Dict[str, str]:
        """Every block that defines tokens, by the selector (or media query) that holds it.

        Four in all: the base ``:root`` palette, the same palette under
        ``prefers-color-scheme: dark``, and the two the Mini App's scheme attribute selects
        (review, #347).
        """
        page = self.page()
        wanted = {
            ":root": r"(?<!\])\:root\s*\{(.*?)\}",
            "@media dark": r"@media \(prefers-color-scheme: dark\)\s*\{\s*:root\s*\{(.*?)\}",
            'attribute dark': r':root\[data-theme="dark"\]\s*\{(.*?)\}',
            'attribute light': r':root\[data-theme="light"\]\s*\{(.*?)\}',
        }
        found: Dict[str, str] = {}
        for name, pattern in wanted.items():
            match = re.search(pattern, page, re.S)
            self.assertIsNotNone(match, "the %s token block is missing" % name)
            found[name] = match.group(1) if match else ""
        return found

    @staticmethod
    def colours(block: str) -> Dict[str, str]:
        """The colour tokens of a block: anything whose value holds a colour literal."""
        return {name: value.strip() for name, value in
                dict(re.findall(r"(--[\w-]+):\s*([^;]+);", block)).items()
                if "#" in value or "rgb" in value}

    @staticmethod
    def tokens(block: str) -> Dict[str, str]:
        return dict(re.findall(r"(--[\w-]+):\s*([^;]+);", block))

    def test_every_navigation_anchor_lands_on_a_section(self):
        page = self.page()
        anchors = set(re.findall(r'href="#([\w-]+)"', page))
        self.assertEqual(anchors, set(self.SECTIONS))
        for name in self.SECTIONS:
            self.assertIn('id="%s"' % name, page, name)

    def test_the_header_shows_the_swarms_health_at_a_glance(self):
        page = self.page()
        self.assertIn('id="health"', page)
        for marker in ("round", "coordinator", "lease", "bots", "today"):
            self.assertIn('pill("%s"' % marker, page, marker)
        # The counts come from the same cards the swarm section draws: one source, two views.
        self.assertIn("counts[bot.badge]", page)

    def test_both_colour_schemes_define_every_colour_token(self):
        light, dark = self.blocks()
        colours = {name: value for name, value in self.tokens(light).items()
                   if "#" in value or "rgb" in value}
        self.assertTrue(colours, "no colour tokens at all")
        missing = sorted(set(colours) - set(self.tokens(dark)))
        self.assertEqual(missing, [], "the dark scheme leaves these undefined")

    def test_every_token_the_stylesheet_uses_is_defined(self):
        page = self.page()
        light, _dark = self.blocks()
        defined = set(self.tokens(light))
        used = set(re.findall(r"var\((--[\w-]+)\)", page))
        self.assertEqual(sorted(used - defined), [], "a var() names a token nothing defines")

    def test_every_scheme_block_is_a_whole_palette(self):
        """Review #347: a scheme must never inherit a token from the other one."""
        palettes = self.palettes()
        base = self.colours(palettes[":root"])
        dark = self.colours(palettes["@media dark"])
        self.assertTrue(base and dark, "no colour tokens found")
        for name in ("attribute dark", "attribute light"):
            self.assertTrue(self.colours(palettes[name]), name)
        # The two dark blocks and the two light blocks are the same palettes.
        self.assertEqual(self.colours(palettes['attribute dark']), dark,
                         "the data-theme=dark palette drifted from prefers-color-scheme")
        self.assertEqual(self.colours(palettes['attribute light']), base,
                         "the data-theme=light palette drifted from the base palette")
        # Every colour token of one palette exists in the other: no leftovers, no gaps.
        self.assertEqual(sorted(base), sorted(dark))

    def test_it_stays_phone_width_first_and_two_columns_when_there_is_room(self):
        page = self.page()
        self.assertIn('name="viewport"', page)
        self.assertIn("width=device-width", page)
        self.assertIn("@media (min-width: 760px)", page)
        self.assertIn("grid-template-columns", page)
        # Nothing is pinned to a fixed pixel width, so nothing can overflow a 360px phone.
        # (min-width is the breakpoint itself; the only fixed sizes are inline-block badges.)
        self.assertEqual(re.findall(r"(?<!min-)(?<!max-)width:\s*[\d.]+px", page), [])

    def test_the_telegram_theme_params_are_read_without_loading_anything(self):
        page = self.page()
        self.assertIn("tgWebAppThemeParams", page)
        self.assertIn("tgWebAppColorScheme", page)
        # The scheme a Mini App reports is *applied*, not only mentioned: it lands on the
        # attribute the stylesheet gives a whole palette to (review, #347).
        self.assertIn("document.documentElement.dataset.theme = SCHEME", page)
        for name in ('[data-theme="dark"]', '[data-theme="light"]'):
            self.assertIn(name, page)
        # ... and a chat that sends colours but no scheme still gets the right palette.
        self.assertIn("function luma(", page)
        self.assertIn("light < 0.45 ? \"dark\" : \"light\"", page)
        # The chat's own colours go on top of that palette, as inline overrides.
        self.assertIn("--bg", page)
        self.assertIn("style.setProperty(token, THEME_PARAMS[key])", page)
        for marker in ("http://", "https://", "<script src", "<link rel=\"stylesheet\""):
            self.assertNotIn(marker, page)

    def test_unknown_values_still_read_as_a_question_mark(self):
        page = self.page()
        self.assertIn('? "?" : String(value)', page)          # num()
        self.assertIn('? "?" : "$" + Number(value).toFixed(2)', page)   # money()
class TestTheWritePath(unittest.TestCase):
    """#342: ``POST /api/action`` -- one write, behind the admin's Mini App login."""

    def server(self, action: Any = None, **fields: Any) -> Any:
        self.asked: list = []

        def handler(payload: Any) -> Any:
            self.asked.append(dict(payload))
            return {"ok": True, "verdict": "run", "text": "Pause done.", "action": "bot.pause"}

        base: Dict[str, Any] = dict(provider=lambda: {"bots": []}, port=0, bot_token=TOKEN,
                                    admin_id=ADMIN_ID, action=action or handler)
        base.update(fields)
        return webui.DashboardServer(**base)

    def post(self, url: str, body: Any = None, *, init: str = "", origin: str = "",
             method: str = "POST", path: str = "") -> Any:
        data = body if isinstance(body, bytes) else json.dumps(body or {"action": "bot.pause"})
        if not isinstance(data, bytes):
            data = data.encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if init:
            headers[webui.INIT_HEADER] = init
        if origin:
            headers["Origin"] = origin
        request = urllib.request.Request(url.rstrip("/") + (path or webui.ACTION_PATH),
                                         data=data, headers=headers,
                                         method=method)
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read() or b"{}")

    def test_a_write_without_init_data_is_refused_even_on_the_loopback(self):
        server = self.server()
        try:
            url = server.start()
            status, answer = self.post(url)
            self.assertEqual(status, 403)
            self.assertEqual(answer["refused"], "auth")
            self.assertFalse(answer["ok"])
            self.assertEqual(self.asked, [])                  # nothing ran
            # ... and the page itself still reads as before, with no initData (#258).
            with urllib.request.urlopen(url.rstrip("/") + webui.STATE_PATH, timeout=5) as got:
                self.assertEqual(got.status, 200)
        finally:
            server.stop()

    def test_a_forged_or_expired_login_is_refused(self):
        server = self.server()
        try:
            url = server.start()
            forged = init_data(hash_override="0" * 64)
            self.assertEqual(self.post(url, init=forged)[0], 403)
            stale = init_data(auth_date=NOW - webui.INIT_MAX_AGE - 60)
            self.assertEqual(self.post(url, init=stale)[0], 403)
            self.assertEqual(self.asked, [])
        finally:
            server.stop()

    def test_a_refused_write_reads_its_body_so_the_connection_closes_cleanly(self):
        """#432 review: an unread body made the close a reset -- WinError 10053 on Windows CI.

        A refusal is answered without the body ever being looked at, and the server then closes.
        Closing a socket that still holds unread bytes sends a reset instead of a clean end, so
        a client that sent its body on its own saw the connection aborted rather than the 403
        that was sent -- what the Windows CI run reported.

        **This only bites where the reset surfaces** (#442): on Linux the read of the 403 wins
        the race, and every ``_drain()`` can be removed with this test still passing. It is the
        Windows run, where the close is observed as ``WinError 10053``, that it guards.
        """
        server = self.server()
        try:
            url = server.start()
            where = urlsplit(url.rstrip("/") + webui.ACTION_PATH)
            body = json.dumps({"action": "bot." + "x" * 2000}).encode("utf-8")
            head = ("POST %s HTTP/1.1\r\nHost: %s\r\n"
                    "Content-Type: application/json\r\n"
                    "Content-Length: %d\r\n\r\n"
                    % (where.path, where.netloc, len(body))).encode("utf-8")
            with socket.create_connection((where.hostname, where.port), timeout=5) as sock:
                sock.sendall(head)                             # the body is still in flight
                time.sleep(0.15)
                sock.sendall(body)
                got = b""
                while b"\r\n\r\n" not in got:
                    chunk = sock.recv(4096)                    # a reset would raise here
                    self.assertTrue(chunk, "the server closed before answering")
                    got += chunk
                head_only, _, rest = got.partition(b"\r\n\r\n")
                self.assertIn(b" 403 ", b" " + head_only.split(b"\r\n")[0] + b" ")
                wanted = int(re.search(rb"Content-Length: (\d+)", head_only).group(1))
                while len(rest) < wanted:
                    chunk = sock.recv(4096)
                    self.assertTrue(chunk, "the server closed before the body was read")
                    rest += chunk
                self.assertFalse(json.loads(rest.split(b"\r\n\r\n")[0])["ok"])
                self.assertEqual(sock.recv(4096), b"")         # a clean end, not a reset
        finally:
            server.stop()
        self.assertEqual(self.asked, [])                     # the refused write never ran

    def test_a_stalled_client_is_answered_instead_of_holding_its_thread(self):
        """#442: a body promised and never sent must be answered, not blocked on for good.

        The refusal drains the body before it answers, so a client that stalls there holds the
        handler's thread. With the window shortened to 0.2s this pins what matters: the 403
        still arrives, and the connection ends, rather than the thread waiting forever.
        """
        server = self.server()
        try:
            with mock.patch.object(webui, "DRAIN_TIMEOUT", 0.2):
                url = server.start()
                where = urlsplit(url.rstrip("/") + webui.ACTION_PATH)
                head = ("POST %s HTTP/1.1\r\nHost: %s\r\n"
                        "Content-Type: application/json\r\n"
                        "Content-Length: 500\r\n\r\n"
                        % (where.path, where.netloc)).encode("utf-8")
                started = time.time()
                with socket.create_connection((where.hostname, where.port), timeout=5) as sock:
                    sock.sendall(head)                     # the body it promises never comes
                    got = b""
                    while True:                            # until the server ends the exchange
                        chunk = sock.recv(4096)
                        if not chunk:
                            break
                        got += chunk
                    self.assertIn(b" 403 ", b" " + got.split(b"\r\n")[0] + b" ")
                    self.assertLess(time.time() - started, 4)
        finally:
            server.stop()
        self.assertEqual(self.asked, [])

    def test_a_login_that_is_not_the_admins_is_refused(self):
        server = self.server()
        try:
            url = server.start()
            # Fresh, so the refusal is the user id and not the age (#445 gave reads a longer
            # window; a write's own window must not be what this test measures).
            status, answer = self.post(url, init=init_data(admin=ADMIN_ID + 1,
                                                           auth_date=time.time()))
            self.assertEqual(status, 403)
            self.assertEqual(answer["refused"], "auth")
            self.assertEqual(self.asked, [])
        finally:
            server.stop()

    def test_a_verified_admin_write_runs_once_with_the_policys_own_words(self):
        server = self.server()
        try:
            url = server.start()
            status, answer = self.post(url, {"action": "bot.pause"},
                                       init=init_data(auth_date=time.time()))
            self.assertEqual(status, 200)
            self.assertEqual(answer["ok"], True)
            self.assertEqual(answer["text"], "Pause done.")
            self.assertEqual(answer["verdict"], "run")
            self.assertEqual(len(self.asked), 1)              # one POST, one run
        finally:
            server.stop()

    def test_a_confirm_answer_carries_its_code_and_runs_on_the_second_post(self):
        ran: list = []

        def handler(payload: Any) -> Any:
            if not payload.get("code"):
                return {"ok": False, "verdict": "confirm", "confirm": "a1b2",
                        "action": "bot.restart", "text": "Tap again to confirm Restart."}
            ran.append(payload["code"])
            return {"ok": True, "verdict": "run", "text": "Restart done."}

        server = self.server(action=handler)
        try:
            url = server.start()
            login = init_data(auth_date=time.time())
            status, asked = self.post(url, {"action": "bot.restart"}, init=login)
            self.assertEqual((status, asked["ok"]), (200, False))
            self.assertEqual(asked["confirm"], "a1b2")
            self.assertEqual(ran, [])                         # the first tap changes nothing
            status, done = self.post(url, {"action": "bot.restart", "code": asked["confirm"]},
                                     init=login)
            self.assertEqual(status, 200)
            self.assertEqual(done["ok"], True)
            self.assertEqual(ran, ["a1b2"])
        finally:
            server.stop()

    def test_only_the_named_fields_of_an_answer_reach_the_wire(self):
        def handler(payload: Any) -> Any:
            return {"ok": True, "verdict": "run", "text": "Pause done.",
                    "chat_id": -1001234567890123, "thread_id": 19286,
                    "token": TOKEN, "path": r"C:\Users\exampleuser\secret", "extra": "dropped"}

        server = self.server(action=handler)
        try:
            url = server.start()
            status, answer = self.post(url, init=init_data(auth_date=time.time()))
            self.assertEqual(status, 200)
            self.assertEqual(sorted(answer), ["ok", "text", "verdict"])
            payload = json.dumps(answer)
            for secret in ("1001234567890123", "19286", TOKEN, "Users", "exampleuser", "dropped"):
                self.assertNotIn(secret, payload)
        finally:
            server.stop()

    def test_a_cross_site_origin_is_refused_before_anything_runs(self):
        server = self.server()
        try:
            url = server.start()
            status, answer = self.post(url, init=init_data(auth_date=time.time()),
                                       origin="https://evil.example.com")
            self.assertEqual(status, 403)
            self.assertEqual(answer["refused"], "origin")
            self.assertEqual(self.asked, [])
        finally:
            server.stop()

    def test_another_path_is_still_read_only(self):
        server = self.server()
        try:
            url = server.start()
            status, _answer = self.post(url, b"{}", path=webui.STATE_PATH,
                                        init=init_data(auth_date=time.time()))
            self.assertEqual(status, 405)
            self.assertEqual(self.asked, [])
        finally:
            server.stop()

    def test_a_server_with_no_action_wired_refuses_the_write_path(self):
        server = webui.DashboardServer(lambda: {"bots": []}, port=0, bot_token=TOKEN,
                                       admin_id=ADMIN_ID)          # no action: read-only
        self.assertIsNone(server.action)
        try:
            url = server.start()
            status, answer = self.post(url, init=init_data(auth_date=time.time()))
            self.assertEqual(status, 405)
            self.assertIn("error", answer)
        finally:
            server.stop()

    def test_a_page_with_no_init_data_window_refuses_every_write(self):
        server = self.server(init_max_age=0)                        # fails closed (#347)
        try:
            url = server.start()
            status, answer = self.post(url, init=init_data(auth_date=time.time()))
            self.assertEqual(status, 403)
            self.assertEqual(answer["refused"], "auth")
            self.assertEqual(self.asked, [])
        finally:
            server.stop()

    def test_a_body_that_is_not_json_or_is_too_big_is_a_400(self):
        server = self.server()
        try:
            url = server.start()
            login = init_data(auth_date=time.time())
            self.assertEqual(self.post(url, b"not json", init=login)[0], 400)
            self.assertEqual(self.post(url, b'["no"]', init=login)[0], 400)
            big = b'{"action": "' + b"a" * (webui.MAX_BODY_BYTES + 1) + b'"}'
            self.assertEqual(self.post(url, big, init=login)[0], 400)
            self.assertEqual(self.asked, [])
        finally:
            server.stop()

    def test_a_handler_that_raises_is_a_503_not_a_traceback(self):
        def broken(payload: Any) -> Any:
            raise RuntimeError("the control blew up")

        server = self.server(action=broken)
        try:
            url = server.start()
            status, answer = self.post(url, init=init_data(auth_date=time.time()))
            self.assertEqual(status, 503)
            self.assertFalse(answer["ok"])
            self.assertNotIn("blew up", json.dumps(answer))
        finally:
            server.stop()


class TestTheReadCommandViews(unittest.TestCase):
    """#344: one view per read command, each from fixed records, nothing unnamed on the wire."""

    def state(self, **fields: Any) -> Dict[str, Any]:
        base: Dict[str, Any] = dict(
            now=NOW,
            snapshots=[snap("Claudebot", BUSY, since=NOW - 180),
                       snap("DeepSeek", IDLE, since=NOW - 720)],
            usage={"Claudebot": usage(turns=9, cost_usd=22.33),
                   "DeepSeek": usage(turns=4, tokens_out=None, cost_usd=0.42)},
            roles={"Claudebot": "coordinator", "DeepSeek": "developer"},
            coordinator="Claudebot",
            peers=[{"alias": "Reasonix", "role": "reviewer", "term": 7, "rev": "6f9c90b",
                    "frozen": False, "path": r"C:\Users\exampleuser\secret",
                    "chat_id": -1001234567890123}],
            drift={"ready": True, "alias": "DeepSeek", "score": 3, "hard": 1, "remind": True,
                   "reset": False, "resets_today": 0, "sessions": {}, "recent": []},
            store={"ready": True, "backend": "telegram", "mode": "live", "enabled": True,
                   "routing": "registry", "owed": "store", "note": ""},
        )
        base.update(fields)
        return webui.watch_state(**base)

    def test_status_and_swarm_are_one_roster(self):
        roster = self.state()["roster"]
        self.assertEqual([bot["alias"] for bot in roster["bots"]], ["Claudebot", "DeepSeek"])
        self.assertEqual(roster["coordinator"], "Claudebot")
        self.assertEqual([peer["alias"] for peer in roster["peers"]], ["Reasonix"])
        bot = roster["bots"][1]
        for name in ("role", "state", "badge", "model", "effort", "rev", "topic"):
            self.assertIn(name, bot)
        self.assertNotIn("path", roster["peers"][0])          # only named fields

    def test_a_peer_that_is_already_a_card_is_not_listed_twice(self):
        roster = self.state(peers=[{"alias": "DeepSeek", "role": "developer"}])["roster"]
        self.assertEqual([peer["alias"] for peer in roster["peers"]], [])

    @staticmethod
    def rule(kind: str, severity: int, at: float) -> Any:
        class Row:
            pass
        row = Row()
        row.kind, row.severity, row.at = kind, severity, at
        row.evidence = r"C:\Users\exampleuser\swarm notes, chat -1001234567890123"
        return row

    def test_drift_publishes_kinds_and_weights_never_evidence_or_session_keys(self):
        view = webui.drift_view(alias="DeepSeek",
                                decided={"score": 3, "hard": 1, "remind": True,
                                         "reset": False, "resets_today": 0},
                                live=[self.rule("deploy_instruction", 2, NOW - 60)],
                                now=NOW)
        self.assertEqual((view["score"], view["hard"]), (3, 1))
        self.assertEqual(view["recent"][0]["kind"], "deploy_instruction")
        self.assertEqual(view["recent"][0]["age"], 60.0)
        payload = json.dumps(view)
        self.assertNotIn("evidence", payload)
        self.assertNotIn("Users", payload)
        # The ledger's own per-session keys are chat:thread, so they are not published at all.
        self.assertNotIn("sessions", view)

    def test_a_real_ledger_key_never_reaches_the_page(self):
        """Review #349: the fixture fed a pre-redacted key, so this leak could not be seen."""
        from tests.test_telegram_channel import GROUP, make_channel, make_config
        channel = make_channel(make_config())
        channel.record_violation("duplicate_reply", "a repeat", chat_id=GROUP, thread_id=19286)
        payload = json.dumps(channel.web_state())
        self.assertNotIn(str(GROUP), payload)
        self.assertNotIn("19286", payload)
        # ... while the ledger itself still holds that key, so a view that passed it on would
        # have been caught here.
        self.assertTrue(any(str(GROUP) in key for key in channel.drift.sessions()))

    def test_state_says_which_backend_and_whether_it_is_ready(self):
        view = webui.state_view(backend="telegram", mode="live", enabled=True, ready=True)
        self.assertEqual((view["backend"], view["mode"], view["ready"]),
                         ("telegram", "live", True))
        # #472: the routing and owed pills went with the flags that fed them.
        self.assertNotIn("routing", view)
        self.assertNotIn("owed", view)
        not_ready = webui.state_view(backend="telegram", mode="live", enabled=True, ready=False)
        self.assertFalse(not_ready["ready"])
        self.assertEqual(not_ready["note"], webui.NOT_READY)
        # A bot with no store at all says so with a null, not a false "broken".
        self.assertIsNone(webui.state_view(backend="off", enabled=False)["ready"])

    def test_drift_table_has_one_row_per_bot_across_the_swarm(self):
        snaps = [
            snap("Claudebot", state=IDLE, drift_score=1, drift_hard=0, drift_resets_today=0, drift_standing="nothing due"),
            snap("DeepSeek", state=IDLE, drift_score=4, drift_hard=2, drift_resets_today=1,
                 drift_standing="a reset is due", drift_kind="rule_break", drift_age=30.0),
            snap("Reasonix", state=IDLE, drift_score=None),
        ]
        serving_drift = {
            "ready": True, "alias": "Claudebot", "score": 2, "hard": 1,
            "remind": False, "reset": True, "resets_today": 0,
            "recent": [{"kind": "deploy_instruction", "severity": 2, "age": 45.0}],
        }
        st = self.state(snapshots=snaps, drift=serving_drift)
        drift = st["drift"]
        self.assertTrue(drift["ready"])
        self.assertIn("bots", drift)
        bots = {b["alias"]: b for b in drift["bots"]}
        self.assertEqual(sorted(bots.keys()), ["Claudebot", "DeepSeek", "Reasonix"])

        # Serving bot uses its own ledger
        claudebot = bots["Claudebot"]
        self.assertTrue(claudebot["reported"])
        self.assertEqual(claudebot["score"], 2)
        self.assertEqual(claudebot["hard"], 1)
        self.assertEqual(claudebot["standing"], "a reset is due")
        self.assertEqual(claudebot["newest_kind"], "deploy_instruction")
        self.assertEqual(claudebot["newest_age"], 45.0)

        # Peer with drift reported from beat snapshot
        deepseek = bots["DeepSeek"]
        self.assertTrue(deepseek["reported"])
        self.assertEqual(deepseek["score"], 4)
        self.assertEqual(deepseek["hard"], 2)
        self.assertEqual(deepseek["resets_today"], 1)
        self.assertEqual(deepseek["standing"], "a reset is due")
        self.assertEqual(deepseek["newest_kind"], "rule_break")
        self.assertEqual(deepseek["newest_age"], 30.0)

        # Peer with un-reported drift shows reported=False and nulls
        reasonix = bots["Reasonix"]
        self.assertFalse(reasonix["reported"])
        self.assertIsNone(reasonix["score"])
        self.assertIsNone(reasonix["hard"])
        self.assertIsNone(reasonix["standing"])
        self.assertIsNone(reasonix["newest_kind"])
        self.assertIsNone(reasonix["newest_age"])

    def test_usage_and_settings_panels_have_inner_containers_and_rows_per_bot(self):
        page = webui.page_html(title="Swarm")
        self.assertIn('<div id="usage-rows"></div>', page)
        self.assertIn('document.getElementById("usage-rows")', page)
        self.assertIn('<div id="settings-rows"></div>', page)
        self.assertIn('document.getElementById("settings-rows")', page)

        snaps = [
            snap("Claudebot", state=IDLE),
            snap("DeepSeek", state=IDLE, model="deepseek", effort="high"),
            snap("Reasonix", state=IDLE, model="reasonix", effort="low"),
        ]
        st = self.state(snapshots=snaps)
        self.assertEqual([b["alias"] for b in st["bots"]], ["Claudebot", "DeepSeek", "Reasonix"])
        self.assertEqual([b["alias"] for b in st["settings"]["bots"]], ["Claudebot", "DeepSeek", "Reasonix"])

    def test_settings_show_the_bot_default_and_the_topic_override(self):
        view = self.state(registry={"ready": True, "topics": [
            {"topic": "Dashboard", "bindings": [{"agent": "DeepSeek", "role": "developer",
                                                 "model": "deepseek", "effort": "high"}]}
        ]})["settings"]
        self.assertEqual(view["bots"][1]["model"], "deepseek")
        self.assertEqual(view["topics"][0]["topic"], "Dashboard")
        self.assertEqual(view["topics"][0]["effort"], "high")

    def test_a_source_nobody_collected_is_null_and_never_an_empty_view(self):
        rendered = self.state(drift=None, store=None, registry=None)
        self.assertIsNone(rendered["drift"])
        self.assertIsNone(rendered["store"])
        # The registry was not read, so there is no answer about topic overrides either --
        # an empty list would read as "no overrides" (review, #349).
        self.assertIsNone(rendered["settings"]["topics"])
        self.assertTrue(rendered["settings"]["bots"])
        # ... while a source that *is* collected but not ready says so in words.
        self.assertEqual(self.state(drift={"ready": False, "text": webui.NOT_READY})
                         ["drift"]["ready"], False)

    def test_only_named_fields_of_every_view_reach_the_wire(self):
        payload = json.dumps(self.state(), sort_keys=True)
        for secret in ("1001234567890123", "C:\\\\Users", "exampleuser"):
            self.assertNotIn(secret, payload)

    def test_memory_is_words_and_a_size_never_a_path(self):
        view = webui.memory_view(text="# lessons\n- be brief")
        self.assertTrue(view["ready"])
        self.assertEqual(view["bytes"], len("# lessons\n- be brief".encode("utf-8")))
        self.assertNotIn("memory-", json.dumps(view))
        self.assertFalse(webui.memory_view(text=None)["ready"])


class TestTheMemoryEndpoint(unittest.TestCase):
    """#344: ``/memory`` is the one view that always needs the admin's login."""

    def server(self, text: Any = "# lessons\n- be brief") -> Any:
        self.reads: list = []

        def provider() -> Any:
            self.reads.append(1)
            return text

        return webui.DashboardServer(lambda: {"bots": []}, port=0, bot_token=TOKEN,
                                     admin_id=ADMIN_ID, memory=provider)

    def get(self, url: str, *, init: str = "") -> Any:
        headers = {webui.INIT_HEADER: init} if init else {}
        request = urllib.request.Request(url.rstrip("/") + webui.MEMORY_PATH, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read() or b"{}")

    def test_the_loopback_without_a_login_is_refused(self):
        server = self.server()
        try:
            status, answer = self.get(server.start())
            self.assertEqual(status, 403)
            self.assertEqual(answer["refused"], "auth")
            self.assertEqual(self.reads, [])                  # nothing was read at all
        finally:
            server.stop()

    def test_a_forged_login_is_refused_too(self):
        server = self.server()
        try:
            status, _answer = self.get(server.start(), init=init_data(hash_override="0" * 64))
            self.assertEqual(status, 403)
            self.assertEqual(self.reads, [])
        finally:
            server.stop()

    def test_the_admin_reads_the_words_and_never_a_path(self):
        server = self.server()
        try:
            status, view = self.get(server.start(), init=init_data(auth_date=time.time()))
            self.assertEqual(status, 200)
            self.assertEqual(view["text"], "# lessons\n- be brief")
            self.assertEqual(view["bytes"], len("# lessons\n- be brief".encode("utf-8")))
            self.assertNotIn("memory-", json.dumps(view))
        finally:
            server.stop()

    def test_a_stranger_cannot_tell_a_wired_page_from_an_unwired_one(self):
        """Review #349: the login is checked before "is anything wired", so both are 403."""
        wired = self.server()
        unwired = webui.DashboardServer(lambda: {"bots": []}, port=0, bot_token=TOKEN,
                                       admin_id=ADMIN_ID)
        try:
            self.assertEqual(self.get(wired.start())[0], 403)
            self.assertEqual(self.get(unwired.start())[0], 403)
        finally:
            wired.stop()
            unwired.stop()

    def test_a_page_with_no_memory_wired_has_no_path(self):
        server = webui.DashboardServer(lambda: {"bots": []}, port=0, bot_token=TOKEN,
                                       admin_id=ADMIN_ID)
        try:
            status, _answer = self.get(server.start(), init=init_data(auth_date=time.time()))
            self.assertEqual(status, 404)
        finally:
            server.stop()


class TestTheReadViewsOnThePage(unittest.TestCase):
    def page(self) -> str:
        return webui.page_html(title="Swarm")

    def test_every_view_has_its_section_and_its_name_in_the_navigation(self):
        page = self.page()
        for name in ("settings", "drift", "state", "memory"):
            self.assertIn('id="%s"' % name, page, name)
            self.assertIn('href="#%s"' % name, page, name)

    def test_the_memory_view_asks_its_own_path_behind_the_login(self):
        page = self.page()
        self.assertIn(webui.MEMORY_PATH, page)
        self.assertIn("const MEMORY =", page)
        self.assertIn("the admin's login is needed to read a bot's memory", page)

    def test_a_view_nobody_read_is_hidden_rather_than_emptied(self):
        page = self.page()
        for marker in ("settings are not being read on this bot",
                       "the state store is not read here",
                       "the drift ledger is not read here",
                       "the registry is not read here, so no topic override is known"):
            self.assertIn(marker, page, marker)

    def test_the_memory_is_not_refetched_on_every_poll(self):
        page = self.page()
        self.assertNotIn("setInterval(memory, EVERY)", page)
        self.assertIn('location.hash === "#memory"', page)

    def test_no_id_appears_twice_in_page_html(self):
        page = self.page()
        ids = re.findall(r'\bid="([^"]+)"', page)
        self.assertTrue(ids, "no ids found in page_html")
        seen = set()
        duplicates = set()
        for i in ids:
            if i in seen:
                duplicates.add(i)
            seen.add(i)
        self.assertEqual(duplicates, set(), f"Duplicate IDs found in page_html: {duplicates}")

    def test_every_section_keeps_its_heading_and_has_distinct_inner_container(self):
        page = self.page()
        for sec, inner in (("usage", "usage-rows"),
                           ("settings", "settings-rows"),
                           ("drift", "drift-table"),
                           ("state", "state-rows"),
                           ("memory", "memory-rows")):
            pattern = rf'<section class="panel" id="{sec}">\s*<h2>[^<]+</h2>\s*<div id="{inner}"></div>\s*</section>'
            self.assertTrue(re.search(pattern, page), f"Section {sec} does not keep its heading or inner {inner}")

class TestTheControlCentre(unittest.TestCase):
    """#345: every wired control on the page, with its confirm step and its off state."""

    def channel(self, **web: Any) -> Any:
        from tests.test_telegram_channel import make_channel, make_config
        return make_channel(make_config(web=dict({"enabled": True, "port": 0}, **web)))

    def rows(self) -> Dict[str, Any]:
        view = self.channel().web_state()["controls"]
        self.assertTrue(view["ready"])
        return {row["action"]: row for row in view["controls"]}

    def test_the_page_is_offered_a_button_per_control_this_build_carries_out(self):
        from swarmly.telegram import control as ct
        view = self.channel().web_state()["controls"]
        self.assertEqual([row["action"] for row in view["controls"]], list(ct.page_actions()))
        for row in view["controls"]:
            self.assertTrue(row["label"], row)
            # Where the button sits is the action's own prefix: on a bot's card, on the swarm,
            # or on a round item -- the page never has to guess.
            self.assertEqual(row["where"], row["action"].split(".", 1)[0], row["action"])

    def test_the_confirm_step_is_the_tables_own(self):
        from swarmly.telegram import control as ct
        for action, row in self.rows().items():
            self.assertEqual(row["confirm"], ct.control(action).confirm, action)
            self.assertEqual(row["report"], ct.control(action).report, action)

    def test_a_picker_carries_its_choices_and_a_typed_control_its_prompt(self):
        rows = self.rows()
        self.assertEqual([choice["value"] for choice in rows["bot.effort"]["choices"]],
                         ["low", "medium", "high", "xhigh", "max"])
        self.assertEqual(rows["bot.effort"]["typed"], "")
        self.assertEqual(rows["swarm.admit"]["typed"], "a bot's @username")
        # Reassigning a role is two picks in one press: which bot, then which role.
        self.assertTrue(rows["swarm.role"]["choices"])
        self.assertTrue(rows["swarm.role"]["then"])

    def test_no_identifier_reaches_the_controls(self):
        from tests.test_telegram_channel import GROUP
        payload = json.dumps(self.channel().web_state()["controls"])
        for secret in (str(GROUP), str(ADMIN_ID), "TEST"):
            self.assertNotIn(secret, payload)

    def test_the_page_has_no_control_it_can_press_without_the_admins_login(self):
        page = webui.page_html()
        # The page's own gate: no verified admin, no enabled button -- and the reason, written
        # down. It reads the *server's* answer (`state.admin`), never the presence of some
        # initData in the URL: a member's login is valid and still not the admin's (#345).
        self.assertIn("let ADMIN = false;", page)
        self.assertIn("ADMIN = Boolean(state.admin);", page)
        self.assertNotIn("Boolean(INIT)", page)
        self.assertIn('document.body.dataset.admin = ADMIN ? "1" : "0";', page)
        self.assertIn("go.disabled = !ADMIN || empty;", page)
        self.assertIn("the controls are disabled", page)
        self.assertIn('id="controls-reason"', page)
        # And the write path is the one POST, with the minted code as its second body.
        self.assertIn('const ACTION = "%s";' % webui.ACTION_PATH, page)
        self.assertIn('verdict === "confirm"', page)
        self.assertIn("post({code})", page)

    def test_the_controls_sit_where_the_thing_they_change_is(self):
        page = webui.page_html()
        self.assertIn('controlsFor(state, "bot", bot.alias)', page)      # on the bot's card
        self.assertIn("controlNode(nudge, item.item)", page)              # on its round item
        self.assertIn('.where === "swarm"', page)                         # the rest in the panel

    def test_the_state_says_whether_this_request_is_the_admin(self):
        """Review #345: a member's valid initData drew live buttons that answered 403."""
        server = webui.DashboardServer(lambda: {"bots": []}, port=0, bot_token=TOKEN,
                                       admin_id=ADMIN_ID)
        try:
            url = server.start()

            def read(init: str = "") -> Any:
                headers = {webui.INIT_HEADER: init} if init else {}
                request = urllib.request.Request(url.rstrip("/") + webui.STATE_PATH,
                                                 headers=headers)
                with urllib.request.urlopen(request, timeout=5) as got:
                    return json.loads(got.read())

            self.assertFalse(read()["admin"])                       # opened locally: no login
            self.assertFalse(read(init_data(admin=ADMIN_ID + 1,
                                            auth_date=time.time()))["admin"])
            self.assertTrue(read(init_data(auth_date=time.time()))["admin"])
        finally:
            server.stop()

    def test_the_own_only_controls_are_drawn_on_this_bots_card_only(self):
        view = self.channel().web_state()["controls"]
        self.assertEqual(view["self"], "Hermes")
        rows = {row["action"]: row for row in view["controls"]}
        # CLI and memory are this bot's own (#373 kept them here); model and effort travel to
        # the bot they name, so they are drawn on every card.
        for action in ("bot.cli", "bot.memory"):
            self.assertTrue(rows[action]["self_only"], action)
        for action in ("bot.model", "bot.effort", "bot.pause", "bot.stop_turn", "swarm.hold"):
            self.assertFalse(rows[action]["self_only"], action)

    def test_each_card_gets_its_own_pick_list(self):
        """#373: a model or effort offered for a bot is *that* bot's list, from its beat."""
        from swarmly.telegram.presence import Pulse
        from swarmly.telegram.snapshot import Snapshot
        channel = self.channel()
        now = channel.presence_clock()
        channel.presence().note(Pulse(alias="Codex", at=now, status=Snapshot(
            alias="Codex", state="idle", at=now, every=60.0, models=("gpt-x", "gpt-y"),
            efforts=("low", "high")).to_dict()), seen_at=now)
        rows = {row["action"]: row for row in channel.web_state()["controls"]["controls"]}
        self.assertEqual([pick["value"] for pick in rows["bot.model"]["per_bot"]["Codex"]],
                         ["gpt-x", "gpt-y"])
        self.assertEqual([pick["value"] for pick in rows["bot.effort"]["per_bot"]["Codex"]],
                         ["low", "high"])
        self.assertIn("Hermes", rows["bot.effort"]["per_bot"])       # this bot's own too
        self.assertEqual(rows["bot.effort"]["per_bot"]["Codex"],
                         [{"label": "low", "value": "low"},
                          {"label": "high", "value": "high"}])
        # The page reads that map before the row's own list, and says so when it is empty.
        page = webui.page_html()
        self.assertIn("button.per_bot[target]", page)
        self.assertIn("has not reported what it can run yet", page)
        # And nothing in it is an identifier.
        import json as _json
        payload = _json.dumps(rows["bot.effort"]["per_bot"])
        self.assertNotIn(str(CHAT), payload)
        # And the page asks the view which bot it is before drawing one on a card.
        page = webui.page_html()
        self.assertIn("const mine = !target || target === view.self;", page)
        self.assertIn("(mine || !row.self_only)", page)

    def test_a_page_that_collected_no_controls_draws_none(self):
        self.assertIsNone(webui.controls_view(None))
        self.assertIsNone(webui.watch_state(now=NOW)["controls"])
        failed = webui.controls_view({"ready": False, "text": "the controls are not readable"})
        self.assertEqual((failed["ready"], failed["controls"]), (False, []))
        self.assertEqual(failed["text"], "the controls are not readable")

    def test_the_controls_view_picks_its_fields_by_name(self):
        view = webui.controls_view({"ready": True, "controls": [
            {"action": "bot.pause", "label": "Pause", "where": "bot", "note": "",
             "chat_id": CHAT, "token": "secret", "choices": [["low", "low"], "not a pair"]}]})
        row = view["controls"][0]
        self.assertEqual(sorted(row), ["action", "choices", "confirm", "label", "note",
                                       "report", "self_only", "typed", "where"])
        self.assertEqual(row["choices"], [{"label": "low", "value": "low"}])
        for secret in ("secret", str(CHAT)):
            self.assertNotIn(secret, json.dumps(view))


class TestAPickSurvivesTheRefresh(unittest.TestCase):
    """#449: the page redraws every 3 s, and a chosen pick must not be wiped before Set.

    The panic the admin reported: pick an effort, the tick redraws the card, and the pick is
    blank again before the button can be pressed -- so the press went out empty and the
    setting looked like it needed a second press. The page keeps a half-done press in
    `PENDING`, keyed by the card's target and the control's `data-for`.
    """

    def page(self) -> str:
        return webui.page_html()

    def test_a_control_keeps_what_was_chosen_until_it_is_pressed(self):
        page = self.page()
        # The map itself, and the two accessors every control goes through.
        self.assertIn("const PENDING = {};", page)
        self.assertIn("function pendingGet(key) {", page)
        self.assertIn("function pendingSet(key, value) {", page)
        # A picker carries its key on the node, so a redraw can find the kept value again.
        self.assertIn("select.dataset.pending = key;", page)
        # And it is put back on the next render, from what was kept.
        self.assertIn("const kept = pendingGet(key);", page)
        self.assertIn("select.value = kept;", page)
        self.assertIn("pendingSet(key, select.value);", page)

    def test_a_typed_value_is_kept_the_same_way(self):
        page = self.page()
        self.assertIn('typed.dataset.pending = pendingKey(target, button.action + ":typed");',
                      page)
        self.assertIn('typed.value = pendingGet(typed.dataset.pending) || "";', page)
        # Kept as typed and trimmed only by the press, so a trailing space is not eaten and the
        # caret does not jump to the end on the next render (review, #449).
        self.assertIn("pendingSet(typed.dataset.pending, typed.value);", page)
        self.assertNotIn("pendingSet(typed.dataset.pending, typed.value.trim());", page)
        self.assertIn("else if (typed) value = typed.value.trim();", page)

    def test_a_pick_is_keyed_by_its_card_and_its_control(self):
        """Two cards offering an effort are two controls: one card's pick is not the other's."""
        page = self.page()
        self.assertIn("function pendingKey(target, forAction) {", page)
        self.assertIn('return (target || "") + "|" + forAction;', page)
        self.assertIn('pendingKey(target, button.action + ":pick")', page)
        self.assertIn('pendingKey(target, button.action + ":then")', page)

    def test_a_kept_choice_that_is_no_longer_offered_is_dropped(self):
        # A bot that stopped offering an effort must not be pressed with the stale one.
        page = self.page()
        self.assertIn("(choices || []).some((choice) => choice.value === kept)", page)
        self.assertIn('else pendingSet(key, "");', page)

    def test_a_press_clears_the_control_it_carried(self):
        page = self.page()
        self.assertIn('[pick, then, typed].forEach((node) => {', page)
        self.assertIn('pendingSet(node.dataset.pending, "");', page)
        self.assertIn('node.value = "";', page)
        # Cleared before the press goes out, so a redraw cannot press it twice.
        self.assertLess(page.index('[pick, then, typed].forEach((node) => {'),
                        page.index("press(button.action, who, value);"))

    def test_the_keyboard_stays_in_the_control_that_had_it(self):
        page = self.page()
        self.assertIn('document.querySelectorAll("[data-pending]")', page)
        self.assertIn("try { nodes[at].focus(); }", page)
        # Restored at the end of a render, once every control is drawn.
        self.assertIn("restoreFocus();", page)
        self.assertLess(page.index("controlsPanel(state);"),
                        page.index("restoreFocus();", page.index("function render(state)")))
        # A tap outside every control is the page's own: no redraw pulls the focus back.
        self.assertIn('target.closest("[data-pending]")', page)

    def test_a_redraw_never_traps_a_keyboard_user_in_a_pick(self):
        """Review #449: clearing FOCUS only on a pointer left tab-out pulled back every 3 s."""
        page = self.page()
        # The restore gives up when something other than a control holds the keyboard.
        self.assertIn("const active = document.activeElement;", page)
        self.assertIn('if (active && active !== document.body', page)
        self.assertIn('!(active.closest && active.closest("[data-pending]"))) {', page)
        # And a keyboard move out of the controls clears it as a tap would.
        self.assertIn('document.addEventListener("focusin", (event) => {', page)
        self.assertLess(page.index('document.addEventListener("focusin"'),
                        page.index("function tick()"))


class TestAnOpenDropdownSurvivesTheRefresh(unittest.TestCase):
    """#481: the 3 s redraw replaced the open `<select>`, so the browser closed its list.

    The admin opened a dropdown to pick a model and the list vanished under the pointer. A
    dropdown is the one control a redraw cannot replace: while one is open the page holds the
    picture, keeps the state the tick fetched, and draws it once the pick is done -- late at
    worst, never skipped.
    """

    def page(self) -> str:
        return webui.page_html()

    def body(self, name: str) -> str:
        """One page function's body: from its `function` line to the next line that closes it."""
        page = self.page()
        start = page.index("function " + name + "(")
        return page[start:page.index("\n}\n", start)]

    def test_a_dropdown_holds_the_redraw_while_it_is_open(self):
        page = self.page()
        # What is being picked in, and what the held ticks fetched.
        self.assertIn('let PICKING = "";', page)
        self.assertIn("let HELD = null;", page)
        render = self.body("render")
        # The hold is the first thing a render does: before a single control is replaced.
        self.assertIn("if (PICKING) {", render)
        self.assertIn("HELD = state;", render)
        self.assertLess(render.index("if (PICKING) {"), render.index("bots.replaceChildren();"))
        self.assertLess(render.index("if (PICKING) {"),
                        render.index("ADMIN = Boolean(state.admin);"))

    def test_the_dropdowns_own_events_start_and_end_the_hold(self):
        watch = self.body("watchPick")
        # Opening it -- with the mouse, or from the keyboard on a select that already had the
        # keyboard and so never fires another `focus`.
        self.assertIn('select.addEventListener("pointerdown", () => holdFor(select));', watch)
        self.assertIn("else holdFor(select);", watch)
        # Ending it: a pick, a tap elsewhere, Escape, or the keyboard leaving the control.
        self.assertIn('select.addEventListener("change", () => {', watch)
        self.assertIn('select.addEventListener("blur", () => releaseHold(select));', watch)
        self.assertIn('if (event.key === "Escape") releaseHold(select);', watch)
        self.assertGreaterEqual(watch.count("releaseHold(select);"), 2)

    def test_a_held_redraw_is_drawn_once_the_pick_is_done(self):
        """Held, not dropped: the page still catches up with what the ticks fetched."""
        release = self.body("releaseHold")
        self.assertIn("const state = HELD;", release)
        self.assertIn("HELD = null;", release)
        self.assertIn("setTimeout(() => { if (!PICKING) render(state); }, 0);", release)
        # And the next real render takes no held state with it.
        self.assertIn("HELD = null;", self.body("render"))

    def test_a_held_redraw_does_not_pass_for_a_current_one(self):
        page = self.page()
        self.assertIn("function heldStamp() {", page)
        self.assertIn('" · held while you pick"', page)
        # The stamp keeps the time of the picture on screen and says it is holding, so a page
        # that is three seconds behind does not read as refreshed just now.
        self.assertIn("heldStamp();", self.body("render"))
        self.assertIn('"refreshed " + state.refreshed', page)

    def test_the_pages_own_focus_does_not_start_a_hold(self):
        """A redraw gives the keyboard back (#449); that focus is not the admin opening a list."""
        page = self.page()
        self.assertIn("let SILENT = false;", page)
        focus = page.index("try { nodes[at].focus(); }")
        self.assertLess(page.index("SILENT = true;"), focus)
        self.assertLess(focus, page.index("SILENT = false;", focus))
        self.assertIn("if (!SILENT) holdFor(select);", page)

    def test_every_dropdown_is_watched_wherever_it_is_drawn(self):
        page = self.page()
        self.assertIn("function watchPick(select, key) {", page)
        # The picker on a card, and the one in a settings form: both, not just one of them.
        self.assertEqual(2, page.count("watchPick(select, key);"))
        # And no dropdown is left with the bare listeners that cannot hold a redraw.
        self.assertNotIn('select.addEventListener("focus", () => rememberFocus(key));', page)

    def test_a_tap_outside_the_controls_releases_the_hold(self):
        """Review #481: a picker dismissed with no blur and no value froze the whole page."""
        page = self.page()
        start = page.index('document.addEventListener("pointerdown"')
        tap = page[start:page.index("\n});", start)]
        # The same handler that lets go of the keyboard lets go of the hold.
        self.assertIn('target.closest("[data-pending]")', tap)
        self.assertIn("releaseHold();", tap)
        self.assertLess(tap.index("[data-pending]"), tap.index("releaseHold();"))
        # And a page left behind mid-pick comes back with no list open: the hold ends there too.
        away = page.index('document.addEventListener("visibilitychange"')
        self.assertIn("if (document.hidden) releaseHold();",
                      page[away:page.index("\n});", away)])
        # A tap that moves the keyboard from one dropdown to another ends the first one's hold,
        # never the second one's -- or the list it just opened would be closed under it.
        self.assertIn('if (from && PICKING && PICKING !== (from.dataset.pending || "")) return;',
                      self.body("releaseHold"))

    def test_the_hold_marker_never_lands_on_an_unavailable_stamp(self):
        """Review #481: a held tick after a failed one must not stamp an error as a hold."""
        stamp = self.body("heldStamp")
        self.assertIn('if (text.indexOf("refreshed ") !== 0) return;', stamp)
        self.assertIn('" · held while you pick"', stamp)
        # The mark is added only past that guard.
        self.assertLess(stamp.index('text.indexOf("refreshed ")'),
                        stamp.index('" · held while you pick"'))


class TestDecoupledDashboardServing(unittest.TestCase):
    """Phase 1: web dashboard serving is decoupled from the coordinator lease."""

    def channel(self, *, alias: str = "Hermes", role: str = "developer",
                peers: Optional[Dict[str, str]] = None, **web: Any) -> Any:
        from tests.test_telegram_channel import make_channel, make_config
        return make_channel(make_config(
            agent={"alias": alias, "name": f"{alias}Bot", "role": role},
            peers=peers or {"Claudebot": "ClaudebotBot", "Codex": "CodexBot"},
            web=dict({"enabled": True, "port": 0}, **web),
        ))

    def test_non_coordinator_binds_when_named_coordinator_is_down(self):
        from swarmly.telegram.presence import Pulse
        channel = self.channel()
        channel.presence_clock = lambda: NOW
        channel.named_coordinator = lambda: "Claudebot"
        channel.current_coordinator = lambda now=None: "Claudebot"
        # Claudebot stopped beating (stale snapshot -> peer_state == "down").
        channel.presence().note(Pulse(
            alias="Claudebot", at=NOW - 1000.0,
            status=Snapshot(alias="Claudebot", state=IDLE, at=NOW - 1000.0, every=60.0).to_dict(),
        ), seen_at=NOW - 1000.0)
        said = channel._sync_web_dashboard(now=NOW)
        try:
            self.assertTrue(said.startswith("serving http://127.0.0.1:"), said)
            self.assertTrue(channel._web_server.running)
        finally:
            if getattr(channel, "_web_server", None) is not None:
                channel._web_server.stop()

    def test_non_primary_waits_grace_while_named_coordinator_is_up_then_binds(self):
        from swarmly.telegram.presence import Pulse
        channel = self.channel()
        channel.presence_clock = lambda: NOW
        channel.named_coordinator = lambda: "Claudebot"
        channel.current_coordinator = lambda now=None: "Claudebot"
        channel.presence().note(Pulse(
            alias="Claudebot", at=NOW,
            status=Snapshot(alias="Claudebot", state=IDLE, at=NOW, every=60.0).to_dict(),
        ), seen_at=NOW)
        starts: list = []
        original_start = webui.DashboardServer.start

        def track_start(srv: Any) -> str:
            starts.append(srv.requested_port)
            return original_start(srv)

        webui.DashboardServer.start = track_start
        try:
            early = channel._sync_web_dashboard(now=NOW)
            self.assertTrue(early.startswith("waiting:"), early)
            self.assertEqual(starts, [])
            still_early = channel._sync_web_dashboard(
                now=NOW + channel.WEB_PRIMARY_GRACE_SECONDS - 1.0)
            self.assertTrue(still_early.startswith("waiting:"), still_early)
            self.assertEqual(starts, [])
            after = channel._sync_web_dashboard(now=NOW + channel.WEB_PRIMARY_GRACE_SECONDS)
            self.assertTrue(after.startswith("serving http://127.0.0.1:"), after)
            self.assertEqual(len(starts), 1)
            self.assertTrue(channel._web_server.running)
        finally:
            webui.DashboardServer.start = original_start
            if getattr(channel, "_web_server", None) is not None:
                channel._web_server.stop()

    def test_running_server_is_not_stopped_by_lease_move_or_pause_or_freeze(self):
        channel = self.channel(role="coordinator")
        channel.is_coordinator = lambda now=None: True
        said = channel._sync_web_dashboard(now=NOW)
        try:
            self.assertTrue(said.startswith("serving http://127.0.0.1:"), said)
            server = channel._web_server
            channel.is_coordinator = lambda now=None: False
            channel.current_coordinator = lambda now=None: "Codex"
            self.assertTrue(channel._sync_web_dashboard(now=NOW).startswith("serving"))
            channel._set_frozen(True, "pause")
            self.assertTrue(channel._sync_web_dashboard(now=NOW).startswith("serving"))
            self.assertIs(channel._web_server, server)
            self.assertTrue(server.running)
        finally:
            if getattr(channel, "_web_server", None) is not None:
                channel._web_server.stop()

    def test_mini_app_url_follows_serving_peer_and_falls_back_to_lease_holder(self):
        from swarmly.telegram.presence import Pulse
        channel = self.channel(public_host="old.example.ts.net")
        channel.named_coordinator = lambda: "Claudebot"
        channel.current_coordinator = lambda now=None: "Claudebot"
        # Claudebot holds the lease, Codex is the one advertising serving=True + public_host.
        channel.presence().note(Pulse(alias="Claudebot", at=NOW, status={
            "at": NOW,
            "web": {"public_host": "claude.example.ts.net",
                    "bot_username": "ClaudebotBot", "serving": False},
        }), seen_at=NOW)
        channel.presence().note(Pulse(alias="Codex", at=NOW, status={
            "at": NOW,
            "web": {"public_host": "codex.example.ts.net",
                    "bot_username": "CodexBot", "serving": True},
        }), seen_at=NOW)
        self.assertEqual(channel.mini_app_url(), "https://t.me/CodexBot?startapp=dashboard")

        # When both Claudebot (named coordinator) and Codex serve, prefer named coordinator.
        channel.presence().note(Pulse(alias="Claudebot", at=NOW, status={
            "at": NOW,
            "web": {"public_host": "claude.example.ts.net",
                    "bot_username": "ClaudebotBot", "serving": True},
        }), seen_at=NOW)
        self.assertEqual(channel.mini_app_url(), "https://t.me/ClaudebotBot?startapp=dashboard")

        # If this bot itself starts serving, its own Mini App address wins.
        said = channel._sync_web_dashboard(now=NOW)
        try:
            self.assertTrue(said.startswith("serving"), said)
            self.assertEqual(channel.mini_app_url(), "https://t.me/HermesBot?startapp=dashboard")
        finally:
            if getattr(channel, "_web_server", None) is not None:
                channel._web_server.stop()


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
