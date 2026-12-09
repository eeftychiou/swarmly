"""The same filters through both readers (#438): the panel's cards and ``/topics``' lines.

The filter function itself is pinned in ``tests/test_topic_filter.py``. What these pin is the
wiring: that ``/topics stage=review`` narrows the registry it prints, that a bad word is said
out loud, and that the page's query reaches the panel -- including through the HTTP request,
which is where a filter could otherwise be parsed and then dropped.
"""

from __future__ import annotations

import asyncio
import unittest

from swarmly.state import keys as K
from swarmly.telegram import topic_filter as tf
from swarmly.telegram import webui
from tests.webpage import page_source
from swarmly.telegram.registry_shadow import RegistryShadow
from tests.test_registry_shadow import HOME, Clock, channel_for

ISSUE_LINK = {"id": "L1", "provider": "github", "kind": "issue",
              "ref": "https://github.com/o/r/issues/3",
              "role": "work", "title": "#3", "status": "open", "phase": "development",
              "added_by": "legacy", "added_at": "2026-10-27T00:00:00Z"}
PR_LINK = {"id": "L2", "provider": "github", "kind": "pr", "ref": "https://github.com/o/r/pull/9",
           "role": "work", "title": "#9", "status": "open", "phase": "review",
           "added_by": "legacy", "added_at": "2026-10-27T00:00:00Z"}
DONE_LINK = {"id": "L3", "provider": "github", "kind": "issue",
             "ref": "https://github.com/o/r/issues/1",
             "role": "work", "title": "#1", "status": "closed", "phase": "done",
             "added_by": "legacy", "added_at": "2026-10-27T00:00:00Z"}


def record(thread, title, links=(), status="open", *, archived=False):
    row = {"topic_id": thread, "chat_id": HOME, "title": title, "status": status,
           "opened_by": "admin", "opened_at": "2026-10-27T00:00:00Z",
           "last_activity": "2026-10-27T00:00:00Z",
           "links": list(links), "agents": {}}
    if archived:
        row["archived"] = True
    return row


class TestSlashTopicsFilters(unittest.TestCase):
    """``/topics stage=review`` prints the same set the panel's chips would."""

    def setUp(self):
        self.clock = Clock()
        self.shadow_channel = channel_for("Claudebot", self.clock)
        self.shadow = RegistryShadow(self.shadow_channel, clock=self.clock)

    def store(self, *records):
        from swarmly.state.store import MemoryLog, MemoryStore
        store = MemoryStore("Claudebot", MemoryLog(clock=self.clock), clock=self.clock)
        asyncio.run(store.start())
        asyncio.run(store.claim_lease(10 ** 6))
        for row in records:
            asyncio.run(store.write(K.topic(row["topic_id"]), row))
        asyncio.run(store.refresh())
        return store

    def test_a_stage_filter_narrows_the_list(self):
        store = self.store(record(11, "developing", [ISSUE_LINK]),
                           record(12, "reviewing", [PR_LINK]))
        text = self.shadow.describe(store, filters=tf.parse(["stage=review"]))
        self.assertIn("reviewing (12)", text)
        self.assertNotIn("developing (11)", text)
        self.assertIn("1 hidden by the filters", text)

    def test_a_type_filter_and_a_state_filter(self):
        store = self.store(record(11, "an issue", [ISSUE_LINK]),
                           record(12, "a pr", [PR_LINK]),
                           record(13, "gone", [DONE_LINK], status="closed"))
        prs = self.shadow.describe(store, filters=tf.parse(["type=pr"]))
        self.assertIn("a pr (12)", prs)
        self.assertNotIn("an issue (11)", prs)
        closed = self.shadow.describe(store, filters=tf.parse(["state=closed"]))
        self.assertIn("gone (13) closed", closed)
        self.assertNotIn("a pr (12)", closed)

    def test_a_finished_topic_with_a_tracking_link_stays(self):
        """#468 as the live registry had it, and the amendment: every slice done and a
        tracking issue linked -- listed; only a reference link -- hidden.

        `/topics` counted the first in "hidden by the filters", so the topic the admin was
        reading was not in its own list.
        """
        tracking = dict(DONE_LINK, id="L9", ref="https://github.com/o/r/issues/423",
                        title="#423", role="tracking", status=None, phase=None)
        reference = dict(tracking, id="L10", kind="doc", ref="drive:/notes",
                         title="notes", role="reference")
        store = self.store(record(11, "finished but tracked", [DONE_LINK, tracking]),
                           record(12, "truly done", [DONE_LINK]),
                           record(13, "finished, reference only", [DONE_LINK, reference]))
        text = self.shadow.describe(store)
        self.assertIn("finished but tracked (11)", text)
        self.assertNotIn("truly done (12)", text)
        self.assertNotIn("finished, reference only (13)", text)
        self.assertIn("2 hidden by the filters", text)

    def test_the_default_view_hides_a_topic_whose_work_is_done(self):
        store = self.store(record(11, "finished", [DONE_LINK]),
                           record(12, "moving", [ISSUE_LINK]))
        text = self.shadow.describe(store)
        self.assertIn("moving (12)", text)
        self.assertNotIn("finished (11)", text)

    def test_the_default_view_hides_work_github_closed_without_a_done_phase(self):
        """#512: the phase was never set, and the item is closed on GitHub all the same."""
        landed = dict(PR_LINK, status="closed")             # phase stays "review"
        store = self.store(record(11, "landed, phase left", [landed]),
                           record(12, "one live item left", [landed, ISSUE_LINK]),
                           record(13, "moving", [ISSUE_LINK]))
        text = self.shadow.describe(store)
        self.assertNotIn("landed, phase left (11)", text)
        self.assertIn("one live item left (12)", text)
        self.assertIn("moving (13)", text)
        self.assertIn("1 hidden by the filters", text)

    def test_an_unknown_filter_is_said_not_swallowed(self):
        store = self.store(record(11, "an issue", [ISSUE_LINK]))
        text = self.shadow.describe(store, filters=tf.parse(["stage=reveiw"]))
        self.assertIn("unknown filter: stage=reveiw", text)
        self.assertIn("an issue (11)", text, "an unknown word must not empty the list")

    def test_nothing_matching_says_so(self):
        store = self.store(record(11, "an issue", [ISSUE_LINK]))
        text = self.shadow.describe(store, filters=tf.parse(["state=closed"]))
        self.assertIn("no topic matches state=closed", text)

    def test_an_admin_who_asked_for_closed_is_not_told_to_ask_again(self):
        store = self.store(record(11, "an issue", [ISSUE_LINK]),
                           record(13, "gone", [DONE_LINK], status="closed"))
        text = self.shadow.describe(store, filters=tf.parse(["state=closed"]))
        self.assertIn("+1 closed (listed above)", text)
        self.assertNotIn("state=closed lists them", text)

    def test_the_closed_count_points_at_the_filter_not_at_all(self):
        store = self.store(record(11, "an issue", [ISSUE_LINK]),
                           record(13, "gone", [DONE_LINK], status="closed"))
        text = self.shadow.describe(store)
        self.assertIn("+1 closed (state=closed lists them)", text)

    def test_archived_topics_are_excluded_until_all_is_set(self):
        """#597: archived=True or status='archived' stays hidden even on state=closed until all."""
        store = self.store(record(11, "live", [ISSUE_LINK]),
                           record(12, "closed one", [DONE_LINK], status="closed"),
                           record(13, "archived flag", [DONE_LINK], status="closed", archived=True),
                           record(14, "archived status", [DONE_LINK], status="archived"))
        default_text = self.shadow.describe(store)
        self.assertNotIn("archived flag", default_text)
        self.assertNotIn("archived status", default_text)
        closed_text = self.shadow.describe(store, filters=tf.parse(["state=closed"]))
        self.assertIn("closed one (12)", closed_text)
        self.assertNotIn("archived flag", closed_text)
        self.assertNotIn("archived status", closed_text)
        all_text = self.shadow.describe(store, filters=tf.parse(["all"]))
        self.assertIn("archived flag (13)", all_text)
        self.assertIn("archived status (14)", all_text)

    def test_all_labels_an_archived_record_archived(self):
        """#599 QA nit: `/topics all` says what the record is, not "closed" (even if open)."""
        store = self.store(record(11, "archived", [DONE_LINK], archived=True),
                           record(12, "archived closed", [DONE_LINK], status="closed",
                                  archived=True))
        text = self.shadow.describe(store, filters=tf.parse(["all"]))
        self.assertIn("archived (11) archived", text)
        self.assertIn("archived closed (12) archived", text)
        self.assertNotIn("archived (11) closed", text)

    def test_search_filter_narrows_slash_topics(self):
        """#597: /topics q=... shares search parity with the dashboard."""
        store = self.store(record(11, "dashboard filters", [ISSUE_LINK]),
                           record(12, "unrelated work", [PR_LINK]))
        text = self.shadow.describe(store, filters=tf.parse(["q=dashboard"]))
        self.assertIn("dashboard filters (11)", text)
        self.assertNotIn("unrelated work (12)", text)
        self.assertIn("1 hidden by the filters", text)


class TestThePanelFilters(unittest.TestCase):
    """``registry_panel`` and ``topic_cards``: the panel's side of the same rule."""

    def cards(self, *records, filters=None):
        return webui.topic_cards(now=1_800_000_000.0, topics=list(records), filters=filters)

    def test_the_default_view_matches_the_command(self):
        cards = self.cards(record(11, "moving", [ISSUE_LINK]),
                           record(12, "finished", [DONE_LINK]))
        self.assertEqual([card["topic"] for card in cards], ["moving"])

    def test_a_topic_github_closed_drops_out_of_the_first_view(self):
        """#512, on the panel's side: same rule as the command, on the cards it filters."""
        landed = dict(PR_LINK, status="closed", phase="review")
        cards = self.cards(record(11, "landed, phase left", [landed]),
                           record(12, "one live item left", [landed, ISSUE_LINK]))
        self.assertEqual([card["topic"] for card in cards], ["one live item left"])

    def test_the_first_view_says_it_is_showing_open(self):
        """#512: the page must not look unfiltered on first open."""
        view = webui.filters_view()
        self.assertEqual(view["selected"], {})
        self.assertTrue(view["default"], "no query at all is the open view")
        self.assertFalse(webui.filters_view(tf.parse(["state=closed"]))["default"])
        page = page_source(title="Swarm", every=3.0)
        self.assertIn('view.default', page)
        self.assertIn('key === "state" && word === "open"', page)

    def test_a_card_says_what_type_each_link_is(self):
        cards = self.cards(record(11, "mixed", [ISSUE_LINK, PR_LINK]))
        self.assertEqual([link["type"] for link in cards[0]["links"]], ["issue", "pr"])

    def test_a_card_reads_as_its_record_does_on_a_tracking_link(self):
        """Review of #469: the panel filters *cards*, `/topics` filters records, and
        ``link_cards`` publishes no status for a non-work link. The rule reads the role
        alone, so the two readers cannot disagree -- pinned on a tracking link that carries
        a state the card does not publish (the shape that made the panel keep it for ever).
        """
        tracking = dict(DONE_LINK, id="L9", ref="https://github.com/o/r/issues/423",
                        title="#423", role="tracking", status="open", phase=None)
        reference = dict(tracking, id="L10", kind="doc", ref="drive:/notes",
                         role="reference")
        for links in ([DONE_LINK, tracking],
                      [DONE_LINK, dict(tracking, status="closed", phase="done")],
                      [DONE_LINK, reference]):
            card_links = webui.link_cards(links, now=1_800_000_000.0)
            self.assertEqual(tf.DEFAULT.topic_ok("open", card_links),
                             tf.DEFAULT.topic_ok("open", links),
                             "the card must not read differently from the record")
        self.assertEqual([card["topic"] for card in self.cards(
            record(11, "finished but tracked", [DONE_LINK, tracking]),
            record(12, "truly done", [DONE_LINK]),
            record(13, "reference only", [DONE_LINK, reference]))],
            ["finished but tracked"])

    def test_a_closed_record_draws_as_closed(self):
        """`state=closed` lists closed records, and a card must not draw one as open."""
        cards = self.cards(record(13, "gone", [DONE_LINK], status="closed"),
                           filters=tf.parse(["state=closed"]))
        self.assertEqual([card["status"] for card in cards], ["closed"])
        page = page_source(title="Swarm", every=3.0)
        self.assertIn('topic.status === "closed"', page)
        self.assertIn('closed ? "closed"', page)

    def test_the_panel_counts_only_what_the_filters_hid(self):
        """Closed records the view never asked for are not "hidden by these filters"."""
        from swarmly.state import keys as K
        from swarmly.state.store import MemoryLog, MemoryStore
        clock = Clock()
        store = MemoryStore("Claudebot", MemoryLog(clock=clock), clock=clock)
        asyncio.run(store.start())
        asyncio.run(store.claim_lease(10 ** 6))          # only the holder writes a record
        for row in (record(11, "an issue", [ISSUE_LINK]),
                    record(12, "a pr", [PR_LINK]),
                    record(13, "gone", [DONE_LINK], status="closed")):
            asyncio.run(store.write(K.topic(row["topic_id"]), row))
        asyncio.run(store.refresh())

        panel = webui.registry_panel(now=1_800_000_000.0, store=store,
                                     filters=tf.parse(["type=pr"]))
        self.assertEqual([card["topic"] for card in panel["topics"]], ["a pr"])
        self.assertEqual(panel["hidden"], 1, "the issue was filtered out; the closed one was "
                                             "never in this view")

    def test_the_filters_view_names_the_choices_and_what_is_selected(self):
        chosen = tf.parse(["type=pr", "stage=review"])
        view = webui.filters_view(chosen)
        self.assertEqual(view["selected"], {"type": "pr", "stage": "review"})
        self.assertEqual(view["choices"]["type"], list(tf.TYPES))
        self.assertTrue(view["asked"])

    def test_panel_excludes_archived_unless_all_is_set(self):
        """#597: archived topics stay hidden even under state=closed unless all is set."""
        topics = [
            record(11, "live", [ISSUE_LINK]),
            record(12, "closed one", [DONE_LINK], status="closed"),
            record(13, "archived flag", [DONE_LINK], status="closed", archived=True),
            record(14, "archived status", [DONE_LINK], status="archived"),
        ]
        self.assertEqual([c["topic"] for c in self.cards(*topics)], ["live"])
        closed = self.cards(*topics, filters=tf.parse(["state=closed"]))
        self.assertEqual([c["topic"] for c in closed], ["closed one"])
        all_cards = self.cards(*topics, filters=tf.parse(["all"]))
        self.assertEqual(
            {c["topic"] for c in all_cards},
            {"live", "closed one", "archived flag", "archived status"},
        )

    def test_registry_panel_round_trips_archived_topics_through_topic_record(self):
        """#597: Topic.from_dict().to_dict() preserves archived=True while status stays open/closed."""
        from swarmly.state import keys as K
        from swarmly.state.records import RecordError, Topic
        from swarmly.state.store import MemoryLog, MemoryStore
        clock = Clock()
        store = MemoryStore("Claudebot", MemoryLog(clock=clock), clock=clock)
        asyncio.run(store.start())
        asyncio.run(store.claim_lease(10 ** 6))
        for row in (
            record(11, "live", [ISSUE_LINK]),
            record(12, "closed one", [DONE_LINK], status="closed"),
            record(13, "archived closed", [DONE_LINK], status="closed", archived=True),
            record(14, "archived open", [ISSUE_LINK], status="open", archived=True),
        ):
            asyncio.run(store.write(K.topic(row["topic_id"]), row))
        asyncio.run(store.refresh())

        with self.assertRaises(RecordError):
            Topic.from_dict(record(15, "bad status", [DONE_LINK], status="archived"))

        default_panel = webui.registry_panel(now=1_800_000_000.0, store=store)
        self.assertEqual([c["topic"] for c in default_panel["topics"]], ["live"])
        closed = webui.registry_panel(now=1_800_000_000.0, store=store,
                                      filters=tf.parse(["state=closed"]))
        self.assertEqual([c["topic"] for c in closed["topics"]], ["closed one"])
        all_panel = webui.registry_panel(now=1_800_000_000.0, store=store,
                                         filters=tf.parse(["all"]))
        self.assertEqual(
            {c["topic"] for c in all_panel["topics"]},
            {"live", "closed one", "archived closed", "archived open"},
        )

    def test_panel_search_filters_cards_and_counts_hidden(self):
        """#597: search narrows topic_cards and registry_panel counts what it hid."""
        from swarmly.state import keys as K
        from swarmly.state.store import MemoryLog, MemoryStore
        clock = Clock()
        store = MemoryStore("Claudebot", MemoryLog(clock=clock), clock=clock)
        asyncio.run(store.start())
        asyncio.run(store.claim_lease(10 ** 6))
        for row in (record(11, "dashboard filters", [ISSUE_LINK]),
                    record(12, "other topic", [PR_LINK]),
                    record(13, "archived match", [DONE_LINK], status="closed", archived=True)):
            asyncio.run(store.write(K.topic(row["topic_id"]), row))
        asyncio.run(store.refresh())

        panel = webui.registry_panel(now=1_800_000_000.0, store=store,
                                     filters=tf.parse(["q=dashboard"]))
        self.assertEqual([c["topic"] for c in panel["topics"]], ["dashboard filters"])
        self.assertEqual(panel["hidden"], 1)
        self.assertEqual(panel["filters"]["selected"], {"q": "dashboard"})


class TestThePageQuery(unittest.TestCase):
    """The URL is the filter: a chip writes it, and the server reads it back (#438)."""

    def provider(self, seen):
        def provide(filters=None):
            seen.append(filters)
            return {"bots": [], "refreshed": "now",
                    "registry": {"ready": True, "topics": [],
                                 "hidden": 0, "filters": webui.filters_view(filters)}}
        return provide

    def start(self, provider):
        server = webui.DashboardServer(provider, port=0)
        return server, server.start()

    def get(self, url, path):
        from urllib.request import urlopen
        with urlopen(url + path) as answer:
            return answer.status, answer.read().decode("utf-8")

    def test_the_request_carries_the_pages_filters_to_the_provider(self):
        import json
        seen = []
        server, url = self.start(self.provider(seen))
        try:
            status, body = self.get(url, webui.STATE_PATH + "?type=pr&stage=review")
            self.assertEqual(status, 200)
            self.assertEqual(seen[-1].types, ("pr",))
            self.assertEqual(seen[-1].stages, ("review",))
            self.assertEqual(json.loads(body)["filters"]["selected"],
                             {"type": "pr", "stage": "review"})
            self.get(url, webui.STATE_PATH)
            self.assertFalse(seen[-1].asked, "a bare request is the default view")
        finally:
            server.stop()

    def test_a_provider_that_takes_no_filters_still_answers(self):
        import json
        server = webui.DashboardServer(lambda: {"bots": []}, port=0)
        url = server.start()
        try:
            status, body = self.get(url, webui.STATE_PATH + "?type=pr")
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body)["filters"]["selected"], {"type": "pr"})
        finally:
            server.stop()

    def test_the_page_keeps_the_filters_in_its_own_url(self):
        """The chips write the query, and the poll carries it: no server round trip to set one."""
        page = page_source(title="Swarm", every=3.0)
        self.assertIn("function filterQuery()", page)
        self.assertIn("function filterSet(key, value)", page)
        self.assertIn('fetch(STATE + filterQuery()', page)
        self.assertIn('id="topic-filters"', page)
        self.assertIn("filterBar(state.registry || {})", page)

    def test_the_request_carries_search_query_to_the_provider(self):
        import json
        seen = []
        server, url = self.start(self.provider(seen))
        try:
            status, body = self.get(url, webui.STATE_PATH + "?q=dashboard")
            self.assertEqual(status, 200)
            self.assertEqual(seen[-1].search, "dashboard")
            self.assertEqual(json.loads(body)["filters"]["selected"], {"q": "dashboard"})
        finally:
            server.stop()

    def test_advanced_filters_and_diagnostics_disclosures(self):
        """#597: search + Include closed/archived + Reset stay visible; chips in Advanced;
        session/rotation/drift bindings in per-topic Diagnostics disclosure.
        """
        page = page_source(title="Swarm", every=3.0)
        self.assertIn("Include closed/archived", page)
        self.assertIn("Advanced filters", page)
        self.assertIn('search.id = "topic-search"', page)
        self.assertIn("Diagnostics", page)
        # type/state/stage chips must be appended into the Advanced disclosure, not bar directly.
        self.assertIn('advancedBody.append(filterChip(', page)
        # bindings (session/turns/drift/rotation) live inside the Diagnostics <details> body.
        self.assertIn('diagBody.append(line)', page)


if __name__ == "__main__":
    unittest.main()
