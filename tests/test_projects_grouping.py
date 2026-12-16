"""Projects-first read-only grouping (dashboard v2 Phase 3, slice 1, #596).

Acceptance from the issue / #593 proposal: config-only and store-backed projects group their
topics correctly; a store ``state: archived`` record overrides ``config.yaml``; an unbound
topic appears exactly once under Other / unassigned; stale (>30d) topics are collapsed but
never hidden, open assigned work (or an owed row) keeps a stale topic expanded, and an
unknown age is visible and open. Nothing here writes.
"""

from __future__ import annotations

import json
import time
import unittest
from types import SimpleNamespace

from swarmly.state import keys as K
from swarmly.telegram import webui
from swarmly.telegram.config import ProjectSettings
from tests.test_desk_state import desk_config
from tests.test_web_dashboard import FakeStore
from tests.webpage import page_source

HOME = -1001234567890
OTHER_CHAT = -1009999999999
NOW = 1_700_000_000.0
DAY = 86400.0


def iso(at: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(at))


def config(projects=None):
    return SimpleNamespace(
        projects=projects or {},
        state=SimpleNamespace(backend="telegram"),
        identity=SimpleNamespace(alias="Hermes", home_channel_id=HOME),
        workspace=SimpleNamespace(root="/tmp/swarm-projects"),
        adapter=SimpleNamespace(cwd=""),
        sandbox=SimpleNamespace(enabled=False),
        source_path=None,
    )


def project(key, repo, topics, *, enabled=True):
    return ProjectSettings(key=key, repo=repo, cwd="/tmp/" + key, topics=list(topics),
                           enabled=enabled)


def work(ref="https://github.com/o/r/issues/592", *, status="open", assigned=True):
    return {
        "id": "L1", "provider": "github", "kind": "issue", "ref": ref, "role": "work",
        "title": ref, "status": status, "phase": ("development" if status == "open" else "done"),
        "phase_at": iso(NOW - 3600), "added_by": "admin", "added_at": iso(NOW - 7200),
        "assignees": ([{"agent": "DeepSeek", "as": "developer"}] if assigned else []),
    }


def topic(thread, title, *, chat=HOME, status="open", last_activity="fresh", links=()):
    if last_activity == "fresh":
        last_activity = iso(NOW - 60)
    return {
        "topic_id": thread, "chat_id": chat, "title": title, "status": status,
        "opened_by": "admin", "opened_at": iso(NOW - 10 * DAY),
        "last_activity": last_activity, "links": list(links), "agents": {},
    }


def store(*topics, projects=None):
    data = {K.topic(row["topic_id"]): row for row in topics}
    for key, record in (projects or {}).items():
        data[K.project(key)] = record
    return FakeStore(data)


def panel(topics=(), *, projects=None, records=None, owed=(), home=HOME):
    views = webui_test_projects(config(projects), records or {})
    return webui.registry_panel(now=NOW, store=store(*topics, projects=records),
                                projects=views, home_chat_id=home, owed=owed)


def webui_test_projects(cfg, records):
    from swarmly.telegram.projects import effective_project_views
    return effective_project_views(cfg, records)


class TestEffectiveProjectViews(unittest.TestCase):
    def test_config_only_and_store_backed_projects_are_both_effective(self):
        cfg = config({"local": project("local", "o/local", [(None, 30)])})
        records = {"swarmly": {"repo": "eeftychiou/swarmly", "topics": [12, 15],
                               "state": "active"},
                   "api": {"repo": "o/api", "topics": [44]}}
        views = webui_test_projects(cfg, records)
        by_key = {view["key"]: view for view in views}
        self.assertEqual(set(by_key), {"swarmly", "api", "local"})
        self.assertEqual(by_key["swarmly"]["state"], "active")
        self.assertEqual(by_key["swarmly"]["repo"], "eeftychiou/swarmly")
        self.assertEqual(by_key["swarmly"]["topics"], [(None, 12), (None, 15)])
        self.assertEqual(by_key["local"]["state"], "active")
        self.assertEqual(by_key["local"]["topics"], [(None, 30)])

    def test_a_config_project_that_is_disabled_is_paused(self):
        cfg = config({"old": project("old", "o/old", [(None, 20)], enabled=False)})
        views = webui_test_projects(cfg, {})
        self.assertEqual(views[0]["state"], "paused")

    def test_a_store_record_without_state_inherits_the_config_disabled(self):
        cfg = config({"old": project("old", "o/old", [(None, 20)], enabled=False)})
        view = webui_test_projects(cfg, {"old": {"repo": "o/old", "topics": [20]}})[0]
        self.assertEqual(view["state"], "paused")

    def test_a_store_archived_record_overrides_an_enabled_config_project(self):
        cfg = config({"old": project("old", "o/old", [(None, 20)], enabled=True)})
        records = {"old": {"repo": "o/old-new", "topics": [20], "enabled": True,
                           "state": "archived"}}
        view = webui_test_projects(cfg, records)[0]
        self.assertEqual(view["state"], "archived")
        self.assertEqual(view["repo"], "o/old-new")


class TestGrouping(unittest.TestCase):
    def test_topics_group_under_their_project_and_an_unbound_topic_appears_once(self):
        projects = {"swarmly": {"repo": "eeftychiou/swarmly", "topics": [12, 15],
                                "state": "active"}}
        result = panel([topic(12, "Dashboard"), topic(15, "Registry"), topic(30, "Loose")],
                       records=projects)
        groups = {group["key"]: group for group in result["projects"]}
        self.assertEqual([card["topic"] for card in groups["swarmly"]["topics"]],
                         ["Dashboard", "Registry"])
        self.assertEqual([card["topic"] for card in result["unassigned"]], ["Loose"])
        # The flat list is still every topic once, for filter/settings readers.
        self.assertEqual(sorted(card["topic"] for card in result["topics"]),
                         ["Dashboard", "Loose", "Registry"])
        seen = [card["topic"] for group in result["projects"]
                for card in group["topics"]] + [card["topic"] for card in result["unassigned"]]
        self.assertEqual(sorted(seen), ["Dashboard", "Loose", "Registry"])

    def test_a_project_with_no_topics_still_has_a_section(self):
        result = panel([topic(30, "Loose")],
                       records={"empty": {"repo": "o/empty", "topics": [99]}})
        groups = {group["key"]: group for group in result["projects"]}
        self.assertIn("empty", groups)
        self.assertEqual(groups["empty"]["topics"], [])

    def test_a_topic_bound_twice_appears_once(self):
        records = {"a": {"repo": "o/a", "topics": [12]},
                   "b": {"repo": "o/b", "topics": [12]}}
        result = panel([topic(12, "Once")], records=records)
        flattened = [card["topic"] for group in result["projects"]
                     for card in group["topics"]] + [card["topic"] for card in result["unassigned"]]
        self.assertEqual(flattened, ["Once"])

    def test_an_external_chat_binding_matches_its_own_chat(self):
        records = {"ext": {"repo": "o/ext", "topics": [f"{OTHER_CHAT}/40"]}}
        result = panel([topic(40, "Elsewhere", chat=OTHER_CHAT)], records=records)
        groups = {group["key"]: group for group in result["projects"]}
        self.assertEqual([card["topic"] for card in groups["ext"]["topics"]], ["Elsewhere"])
        self.assertEqual(result["unassigned"], [])

    def test_the_flat_cards_say_which_project_they_are_in(self):
        result = panel([topic(12, "In"), topic(30, "Out")],
                       records={"a": {"repo": "o/a", "topics": [12]}})
        by_title = {card["topic"]: card for card in result["topics"]}
        self.assertEqual(by_title["In"]["project"], "a")
        self.assertIsNone(by_title["Out"]["project"])

    def test_no_topic_or_chat_ids_reach_the_registry_wire(self):
        result = panel([topic(12, "Dashboard"), topic(30, "Loose")],
                       records={"a": {"repo": "o/a", "topics": [12]}})
        payload = json.dumps(result, sort_keys=True)
        for secret in (str(HOME), str(12), str(30), str(OTHER_CHAT)):
            self.assertNotIn(secret, payload)


class TestStaleTopics(unittest.TestCase):
    def cards(self, rows, **kwargs):
        from swarmly.telegram import webui as ui
        owed = kwargs.pop("owed", None)
        if owed is None:
            return ui.topic_cards(now=NOW, topics=rows, **kwargs)
        return ui.topic_cards(now=NOW, topics=rows, owed=owed, **kwargs)

    def test_a_stale_topic_is_collapsed_but_still_on_the_panel(self):
        card = self.cards([topic(12, "Old", last_activity=iso(NOW - 31 * DAY))])[0]
        self.assertIs(card.get("stale"), True)
        self.assertGreater(card.get("age_days", -1), 30)
        self.assertIs(card.get("collapsed"), True)
        self.assertIs(card.get("active_work"), False)

    def test_an_unknown_age_is_not_stale_and_stays_open(self):
        card = self.cards([topic(12, "Unknown", last_activity="")])[0]
        self.assertIs(card.get("stale"), False)
        self.assertIsNone(card.get("age_days", "missing"))
        self.assertIs(card.get("collapsed"), False)

    def test_stale_with_open_assigned_work_stays_expanded(self):
        card = self.cards([topic(12, "Busy", last_activity=iso(NOW - 40 * DAY),
                                 links=[work("#592")])])[0]
        self.assertIs(card.get("stale"), True)
        self.assertIs(card.get("active_work"), True)
        self.assertIs(card.get("collapsed"), False)

    def test_stale_with_an_owed_row_matching_its_work_stays_expanded(self):
        owed = [SimpleNamespace(item="#592")]
        card = self.cards([topic(12, "Owed", last_activity=iso(NOW - 40 * DAY),
                                 links=[work("#592", assigned=False)])], owed=owed)[0]
        self.assertIs(card.get("stale"), True)
        self.assertEqual(card.get("owed"), 1)
        self.assertIs(card.get("active_work"), True)
        self.assertIs(card.get("collapsed"), False)

    def test_a_stale_topic_stays_visible_in_its_project(self):
        result = panel([topic(12, "Old", last_activity=iso(NOW - 31 * DAY))],
                       records={"a": {"repo": "o/a", "topics": [12]}})
        self.assertEqual([card["topic"] for card in result["projects"][0]["topics"]],
                         ["Old"])
        self.assertEqual(result["projects"][0]["stale"], 1)


class TestTheWireSanitizesProjects(unittest.TestCase):
    def test_watch_state_publishes_project_records_without_their_bindings(self):
        cfg = config({"local": project("local", "o/local", [(None, 30)])})
        views = webui_test_projects(cfg, {"swarmly": {"repo": "o/s", "topics": [12]}})
        state = webui.watch_state(now=NOW, projects=views,
                                  registry=webui.registry_panel(
                                      now=NOW, store=store(topic(12, "Dashboard")),
                                      projects=views, home_chat_id=HOME))
        self.assertEqual({row["key"] for row in state["projects"]},
                         {"swarmly", "local"})
        for row in state["projects"]:
            self.assertNotIn("topics", row)
        payload = json.dumps(state, sort_keys=True)
        for secret in (str(HOME), str(12), str(30)):
            self.assertNotIn(secret, payload)


class TestTheWorkerWiring(unittest.TestCase):
    def channel(self):
        from tests.test_telegram_channel import make_channel, make_config
        cfg = make_config(
            state={"backend": "telegram"},
            projects={"local": {"repo": "o/local", "cwd": "/tmp/local", "topics": [30]}})
        channel = make_channel(cfg)
        channel.registry_store = lambda: FakeStore({
            K.project("swarmly"): {"repo": "eeftychiou/swarmly", "topics": [12],
                                   "state": "active"},
            K.project("local"): {"repo": "o/local", "topics": [30], "state": "archived"},
        })
        return channel

    def test_web_projects_merges_config_and_store_and_store_state_wins(self):
        views = {view["key"]: view for view in self.channel().web_projects()}
        self.assertEqual(views["swarmly"]["state"], "active")
        self.assertEqual(views["local"]["state"], "archived")

    def test_web_state_carries_grouped_projects_and_the_flat_topics(self):
        state = self.channel().web_state(now=NOW)
        self.assertEqual([row["key"] for row in state["projects"]], ["swarmly", "local"])
        groups = {group["key"]: group for group in state["registry"]["projects"]}
        self.assertEqual(groups["swarmly"]["state"], "active")
        self.assertEqual(groups["local"]["state"], "archived")
        self.assertEqual(state["registry"]["unassigned"], [])


class TestTheDeskProjects(unittest.TestCase):
    def test_the_desk_exposes_the_store_projects_and_groups_its_topics(self):
        from swarmly.telegram.desk.state import DeskState
        data = {
            K.project("swarmly"): {"repo": "eeftychiou/swarmly", "topics": [7],
                                   "state": "active"},
            K.project("old"): {"repo": "o/old", "topics": [8], "state": "archived"},
            K.topic(7): topic(7, "Desk page"),
            K.topic(8): topic(8, "Old topic"),
            K.topic(9): topic(9, "Loose"),
        }
        desk = DeskState(desk_config("/tmp/desk-projects"), store=FakeStore(data))
        views = {view["key"]: view for view in desk.projects()}
        self.assertEqual(views["swarmly"]["state"], "active")
        self.assertEqual(views["old"]["state"], "archived")
        self.assertEqual(views["swarmly"]["topics"], [(None, 7)])
        panel = desk.registry(now=NOW)
        groups = {group["key"]: group for group in panel["projects"]}
        self.assertEqual([card["topic"] for card in groups["swarmly"]["topics"]],
                         ["Desk page"])
        self.assertEqual([card["topic"] for card in panel["unassigned"]], ["Loose"])
        self.assertEqual([card["topic"] for card in groups["old"]["topics"]], ["Old topic"])


class TestThePageShowsProjects(unittest.TestCase):
    def test_the_page_renders_project_sections_and_the_unassigned_group(self):
        page = page_source()
        self.assertIn("project-group", page)
        self.assertIn("Other / unassigned", page)
        self.assertIn("topic.collapsed", page)
        self.assertIn("age unknown", page)
        # The reader's collapse choice survives a reload in this tab (browser storage, not
        # swarm state) -- and the page still works when storage refuses it.
        self.assertIn('sessionStorage.setItem("dashboard-open:', page)

    def test_the_page_keeps_the_filter_bar_and_the_existing_card_markers(self):
        page = page_source()
        self.assertIn('id="topic-filters"', page)
        self.assertIn("registry not ready", page)
        self.assertIn("no open topics yet", page)


if __name__ == "__main__":
    unittest.main()
