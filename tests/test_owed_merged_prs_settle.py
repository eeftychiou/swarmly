"""#854: a merged PR closes its WAIT-opened verdict and CI rows.

Live, 18 Dec: rows stayed open in ``state/owed/`` although ``owed-merged.json`` listed the
PR, and the logs had no "on GitHub" closes. #801's read filter (``ref_closed``) hides an open
row once its ref is known merged -- including from the settle that is supposed to persist the
close, and from the re-read it does right after learning the merge. These tests read the raw
row files so a row hidden from ``open_rows`` cannot look closed.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from swarmly.telegram import wait_line
from tests.test_owed_closed_refs import NOW, REPO, legacy_channel
from tests.test_telegram_channel import run

HEAD = "c48fdee"


def wait_rows(head=HEAD):
    return [
        wait_line.parse_line(f"WAIT review #846 head {head} from Reasonix",
                             topic="tg-1", repo=REPO, at=NOW),
        wait_line.parse_line(f"WAIT ci #846 head {head}", topic="tg-1", repo=REPO, at=NOW),
    ]


class TestMergedPrClosesWaitOpenedRows(unittest.TestCase):

    def channel(self, tmp):
        channel = legacy_channel(tmp, github={"login": "x"})
        channel.owed_item_reader = lambda repo, label: "merged"
        channel.owed_verdict_reader = lambda repo, label: []
        channel.is_coordinator = lambda now=None: True
        return channel

    def raw_rows(self, store):
        return {row.id: row for row in store.held()}

    def test_a_pr_merged_this_beat_closes_its_wait_verdict_and_ci_rows(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel = self.channel(tmp)
            store = channel.owed_store()
            rows = wait_rows()
            store.save_all(rows)
            run(channel.owed_settle_from_github(now=NOW))
            raw = self.raw_rows(store)
            self.assertEqual(sorted(raw), sorted(row.id for row in rows))
            still_open = [row.id for row in raw.values() if row.is_open]
            self.assertEqual(still_open, [])
            for row in raw.values():
                self.assertEqual(row.closed_by, f"auto: {REPO}#846 merged")

    def test_a_merge_already_learned_still_closes_the_rows_when_settle_runs(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel = self.channel(tmp)
            store = channel.owed_store()
            rows = wait_rows()
            store.save_all(rows)
            channel._owed_note_merged([(REPO, "#846")])
            run(channel.owed_settle_from_github(now=NOW))
            raw = self.raw_rows(store)
            self.assertEqual([row.id for row in raw.values() if row.is_open], [])
            for row in raw.values():
                self.assertEqual(row.closed_by, f"auto: {REPO}#846 merged")

    def test_a_merged_key_in_another_case_or_without_hash_still_matches(self):
        with tempfile.TemporaryDirectory() as tmp:
            channel = self.channel(tmp)
            channel.owed_item_reader = lambda repo, label: "open"
            store = channel.owed_store()
            rows = wait_rows()
            store.save_all(rows)
            Path(tmp, "owed-merged.json").write_text(
                json.dumps([["ORG/APP", "846"]]), encoding="utf-8")
            run(channel.owed_settle_from_github(now=NOW))
            raw = self.raw_rows(store)
            self.assertEqual([row.id for row in raw.values() if row.is_open], [])


if __name__ == "__main__":
    unittest.main()
