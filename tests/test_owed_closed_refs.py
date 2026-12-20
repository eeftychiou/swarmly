"""Owed rows expire when their ref closes or merges (#801).

The project brief carried stale rows for work that merged long ago (#706-#712, #697/#698/#704,
#773): the table kept an open row until some fact happened to settle it, and the brief also
listed rows by topic even when their item was already closed in the registry. Now a read of
the table (both owed backends) drops an open row whose ref is already closed or merged, using
local facts -- the registry's done/closed work links and the GitHub states the transport has
already learned. Unknown or unreadable state keeps the row, and a read never calls GitHub.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from swarmly.telegram import owed as ow
from swarmly.telegram.owed import OwedStore, Row
from tests.test_project_brief import BriefCase, work
from tests.test_telegram_channel import make_channel, make_config

REPO = "org/app"
NOW = 2_000_000.0


def legacy_channel(tmp: str, *, projects=None, **overrides):
    """A channel on the legacy owed path (state backend off, state dir only)."""
    cfg = make_config(
        agent={"alias": "Hermes"},
        state={"dir": tmp},
        projects=projects or {"swarmly": {"repo": REPO, "cwd": "."}},
        **overrides,
    )
    channel = make_channel(cfg)
    channel._owed_merged_path = lambda: Path(tmp) / "owed-merged.json"
    return channel


def row(item: str, debtor: str = "DeepSeek", kind: str = "progress", topic: str = "tg-9645",
        **kw):
    if kind == "verdict":
        kw.setdefault("head", "abcdef1")
        kw.setdefault("owes", "a review verdict")
    else:
        kw.setdefault("owes", "a report")
    return Row(kind=kind, item=item, debtor=debtor, topic=topic,
               created_at=NOW - 86400, updated_at=NOW - 86400, **kw)


def registry_links(*links):
    """A ready registry store whose one topic carries *links* (work item records)."""
    records = [{"id": f"L{n}", "provider": "github", "kind": "issue", "role": "work",
                "ref": f"https://github.com/{repo}/issues/{num}", "status": status,
                "phase": phase, "added_at": "2026-01-01T00:00:00Z"}
               for n, (repo, num, status, phase) in enumerate(links, 1)]

    class Store:
        ready = True

        def keys(self, prefix=""):
            return ["topic/307"]

        def read(self, key):
            return {"links": records}

    return Store()


class StoreBackendClosedRefsTests(BriefCase):
    """Store backend (``state.backend: telegram``): table via OwedStore, brief via store keys."""

    def setUp(self):
        super().setUp()
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)

    def store_channel(self):
        channel, store = self.channel()
        self.swarm_lease(store)
        self.project_lease(channel)
        channel.config.state.dir = self._tmp.name
        channel._owed_merged_path = lambda: Path(self._tmp.name) / "owed-merged.json"
        return channel, store

    def test_a_done_work_item_is_dropped_from_the_table_and_the_brief(self):
        """closed -> dropped: registry link closed/done; open link's row stays."""
        channel, store = self.store_channel()
        self.topic(store, [work("645", phase="development", status="open", ident="L2"),
                           work("646", phase="done", status="closed", ident="L3")])
        self.owed("DeepSeek", rows=[row("#645"), row("#646", "Codex", kind="verdict")])
        self.loop.run_until_complete(store.refresh())

        note = self.note(channel)
        self.assertIn("DeepSeek owes a report for #645", note)
        self.assertNotIn("#646", note)

        async def read_open():
            return channel.owed_store().open_rows()

        rows = self.loop.run_until_complete(read_open())
        self.assertEqual([(r.debtor, r.item) for r in rows], [("DeepSeek", "#645")])

    def test_an_open_pr_keeps_a_verdict_row_on_an_older_head(self):
        """open -> kept: an open PR's old-head verdict row keeps its current rules."""
        channel, store = self.store_channel()
        self.topic(store, [work("645", phase="review", status="open", ident="L2")])
        old_head = row("#645", "Claudebot", kind="verdict", head="aaaaaaa")
        self.owed("Claudebot", rows=[old_head])
        self.loop.run_until_complete(store.refresh())

        note = self.note(channel)
        self.assertIn("Claudebot owes a review verdict", note)

        async def read_open():
            return channel.owed_store().open_rows()

        rows = self.loop.run_until_complete(read_open())
        self.assertEqual([(r.debtor, r.item) for r in rows], [("Claudebot", "#645")])

    def test_reading_the_brief_and_table_never_calls_github(self):
        """No gh call per row per turn: the filter only reads local registry/learned state."""
        channel, store = self.store_channel()
        self.topic(store, [work("645", phase="development", status="open", ident="L2"),
                           work("646", phase="done", status="closed", ident="L3")])
        self.owed("DeepSeek", rows=[row("#645"), row("#646", "Codex", kind="verdict")])
        self.loop.run_until_complete(store.refresh())
        asked = []
        channel.owed_item_reader = lambda repo, label: asked.append((repo, label)) or "closed"

        self.note(channel)

        async def read_open():
            return channel.owed_store().open_rows()

        rows = self.loop.run_until_complete(read_open())
        self.assertEqual([r.item for r in rows], ["#645"])
        self.assertEqual(asked, [])


class LegacyBackendClosedRefsTests(unittest.TestCase):
    """Legacy owed backend (state dir/documents, no state store): GitHub learned state."""

    def test_a_merged_pr_row_is_dropped(self):
        """merged PR -> dropped (GitHub's merged note on disk; legacy backend)."""
        with tempfile.TemporaryDirectory() as tmp:
            channel = legacy_channel(tmp)
            store = channel.owed_store()
            store.save_all([row("#646", kind="merge", head="abcdef1")])
            channel._owed_note_merged([(REPO, "#646")])
            self.assertEqual(store.open_rows(now=NOW), [])
            self.assertIn("nothing", store.summary(now=NOW))

    def test_a_closed_pr_row_is_dropped(self):
        """closed (unmerged) PR -> dropped (GitHub's closed note on disk; legacy backend)."""
        with tempfile.TemporaryDirectory() as tmp:
            channel = legacy_channel(tmp)
            store = channel.owed_store()
            store.save_all([row("#647", kind="merge", head="abcdef2")])
            channel._owed_note_closed([(REPO, "#647")])
            self.assertEqual(store.open_rows(now=NOW), [])
            self.assertIn("nothing", store.summary(now=NOW))

    def test_registry_done_checks_the_rows_own_repo(self):
        """Two projects: done in another repo never drops an open row; an unknown repo keeps it."""
        with tempfile.TemporaryDirectory() as tmp:
            projects = {"alpha": {"repo": "org/a", "cwd": ".", "topics": [9645]},
                        "beta": {"repo": "org/b", "cwd": ".", "topics": [9646]}}
            channel = legacy_channel(tmp, projects=projects)
            channel.topics.remember(-1001234567890, 9645, "alpha")
            channel.topics.remember(-1001234567890, 9646, "beta")
            channel.state_link.store = registry_links(("org/b", 645, "closed", "done"),
                                                      ("org/b", 646, "closed", "done"))
            store = channel.owed_store()
            store.save_all([
                row("#645", "DeepSeek", topic="tg-9645"),      # org/a#645 is open -> kept
                row("#645", "Codex", topic="tg-9646"),         # org/b#645 is done -> dropped
                row("#646", "DeepSeek", topic="tg-9999"),      # unknown repo -> kept
            ])
            self.assertEqual(
                sorted((r.debtor, r.item) for r in store.open_rows(now=NOW)),
                [("DeepSeek", "#645"), ("DeepSeek", "#646")])

    def test_unknown_or_unreadable_state_keeps_the_row(self):
        """unknown/unreadable -> kept (fail safe): no learned state, corrupt files, broken store."""
        with tempfile.TemporaryDirectory() as tmp:
            channel = legacy_channel(tmp)

            class BrokenStore:
                ready = True

                def keys(self, prefix=""):
                    raise RuntimeError("store unreadable")

                def read(self, key):
                    raise RuntimeError("store unreadable")

            channel.state_link.store = BrokenStore()
            Path(tmp, "owed-merged.json").write_text("{not json", encoding="utf-8")
            Path(tmp, "owed-closed.json").write_text("{not json", encoding="utf-8")
            store = channel.owed_store()
            store.save_all([row("#648")])
            kept = store.open_rows(now=NOW)
            self.assertEqual([r.item for r in kept], ["#648"])


class OwedStoreFailSafeTests(unittest.TestCase):
    """The store hook itself keeps a row when its reader raises."""

    def test_a_reader_that_raises_keeps_the_row(self):
        with tempfile.TemporaryDirectory() as tmp:
            def broken(_row):
                raise RuntimeError("cannot tell")

            store = OwedStore("Hermes", state_dir=Path(tmp), clock=lambda: NOW,
                              ref_closed=broken)
            store.save_all([row("#649")])
            self.assertEqual([r.item for r in store.open_rows(now=NOW)], ["#649"])

    def test_a_reader_that_says_closed_drops_only_open_rows(self):
        """The filter drops an open row, and keeps a closed copy of the same ref for fold/reopen."""
        with tempfile.TemporaryDirectory() as tmp:
            store = OwedStore("Hermes", state_dir=Path(tmp), clock=lambda: NOW,
                              ref_closed=lambda r: r.item == "#650")
            closed = row("#650", "Codex", owes="an old report")
            closed.state = "closed"
            store.save_all([row("#650"), row("#651"), closed])
            self.assertEqual([r.item for r in store.open_rows(now=NOW)], ["#651"])
            loaded = sorted((r.item, r.debtor, r.state) for r in store.load())
            self.assertEqual(loaded, [("#650", "Codex", "closed"), ("#651", "DeepSeek", "open")])


if __name__ == "__main__":
    unittest.main()
