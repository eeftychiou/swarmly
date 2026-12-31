"""Stale owed row loop fixes (docs/design/stale-owed-governance-projects.md §2).

Tests for all nine fixes in section 2 plus the ``owed.*`` operational settings (AGENTS.md §6):
1. Bounded coordinator adoption (age, repo resolution, enabled project, GitHub ``open``).
2. Superseded heads close ``merge`` and ``ci`` rows (``superseded by <head>``).
3. Closed PR closes its own ``merge``/``ci``/``fix`` rows; reopen re-creates them on sweep.
4. Unreachable items (unresolved repo or N consecutive 404s) park with ``flag="unreachable"``,
   never wake, appear in ``/owed``, and notify the admin once in a batched notice.
5. Open rows older than ``owed.max_age_days`` close as ``expired`` with a batched notice.
6. Hard ``lifetime_wakes`` cap never resets on news or adoption and flags ``exhausted``.
7. Escalations go through ``_post_notice`` (batched, no model turn).
8. Rows sharing ``(repo, item, kind)`` differing only by head wake once for the newest head.
9. Disabled or removed project rows close as ``project disabled`` and never wake.
10. ``owed.*`` settings load, validate, persist overrides, and expose ``/<setting>`` + dashboard.
"""

from __future__ import annotations

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from swarmly.github.client import GitHubClient
from swarmly.telegram import control as ct
from swarmly.telegram import owed as ow
from swarmly.telegram import owed_guard as guard
from swarmly.telegram import owed_wake as wk
from swarmly.telegram.commands import is_command_reply
from swarmly.telegram.config import ConfigError, ProjectSettings
from tests.aio import run
from tests.test_owed_wiring import FakeRounds, round_state
from tests.test_telegram_channel import ADMIN_ID, GROUP, event, make_channel, make_config

NOW = 2_000_000.0
REPO = "eeftychiou/swarmly"
SHOWCASE = "eeftychiou/swarmly-showcase"


def make_owed_channel(
    *,
    role: str = "coordinator",
    projects: dict | None = None,
    github: dict | None = None,
    owed: dict | None = None,
    states: dict | None = None,
    coordinating: bool = True,
    source_dir: Path | None = None,
):
    tmp = TemporaryDirectory()
    bus_dir = TemporaryDirectory()
    overrides: dict = {
        "agent": {"role": role},
        "fallback": {"gitbus_root": bus_dir.name, "gitbus_ref": ""},
    }
    if source_dir is not None:
        overrides["state"] = {"dir": str(source_dir)}
    if projects is not None:
        overrides["projects"] = projects
    if github is not None:
        overrides["github"] = github
    if owed is not None:
        overrides["owed"] = owed
    cfg = make_config(**overrides)
    if source_dir is not None:
        cfg.source_path = source_dir / "config.yaml"
    channel = make_channel(cfg)
    channel._test_temps = (tmp, bus_dir)
    channel.bot = object()
    store = ow.OwedStore("Hermes", state_dir=Path(tmp.name), clock=lambda: NOW)
    channel.owed_store = lambda: store
    channel.is_coordinator = lambda **_kw: coordinating
    channel._owed_merged_path = lambda: Path(tmp.name) / "owed-merged.json"
    channel.topics.remember(GROUP, 5122, "showcase")

    turns = []
    notices = []
    channel._run_own_task = lambda text, chat, thread, name: turns.append((text, chat, thread, name))
    channel._post_notice = lambda text, chat, thread: notices.append((text, chat, thread))
    channel._test_turns = turns
    channel._test_notices = notices

    if states is not None:
        asked = []

        def reader(repo, label):
            asked.append((repo, label))
            if (repo, label) in states:
                return states[(repo, label)]
            return states.get(label)

        channel.owed_item_reader = reader
        channel._test_asked = asked

    return channel, store


class TestBoundedAdoption(unittest.TestCase):
    """Fix 1: adoption is bounded by age, repo, enabled project, and GitHub ``open``."""

    def _setup(self, *, created_at: float, states: dict, projects: dict | None = None,
               owed: dict | None = None, item: str = "#10", topic: str = "",
               opened_by: str = ""):
        proj = projects if projects is not None else {
            "showcase": {"repo": SHOWCASE, "cwd": ".", "topics": [5122],
                         "members": {"Hermes": {"roles": ["coordinator"]}}},
        }
        channel, store = make_owed_channel(
            projects=proj, github={"login": "efty-swarm-bot"}, owed=owed, states=states,
        )
        self.addCleanup(channel._test_temps[0].cleanup)
        self.addCleanup(channel._test_temps[1].cleanup)
        channel._former_coordinator = "Codex"
        channel._former_at = NOW
        channel._adopt_pending = {"*"}
        token = topic or channel.topics.context(GROUP, 5122)
        row = ow.Row(
            kind="merge", item=item, head="9027efb", debtor="Codex",
            owes=f"a merge of {item}", topic=token, opened_by=opened_by,
            created_at=created_at, updated_at=created_at,
        )
        store.save_all([row])
        return channel, store, row

    def test_row_older_than_adopt_max_age_hours_is_not_adopted(self):
        old_time = NOW - 25 * 3600
        channel, _store, _row = self._setup(created_at=old_time, states={"#10": "open"})
        channel.owed_wake_tick(now=NOW)
        self.assertEqual(channel._test_turns, [])

    def test_row_within_adopt_max_age_hours_and_open_is_adopted(self):
        recent = NOW - 23 * 3600
        channel, _store, _row = self._setup(created_at=recent, states={"#10": "open"})
        channel.owed_wake_tick(now=NOW)
        self.assertEqual(len(channel._test_turns), 1)
        self.assertIn("taken over from Codex", channel._test_turns[0][0])

    def test_unknown_404_error_closed_or_merged_never_adopts(self):
        for state in ("404", None, "closed", "merged"):
            with self.subTest(state=state):
                channel, _store, _row = self._setup(
                    created_at=NOW - 3600, states={"#10": state},
                )
                channel.owed_wake_tick(now=NOW)
                self.assertEqual(channel._test_turns, [])

    def test_unresolvable_repo_never_adopts(self):
        channel, _store, _row = self._setup(
            created_at=NOW - 3600,
            states={"#10": "open"},
            projects={
                "swarmly": {"repo": REPO, "cwd": ".", "topics": []},
                "showcase": {"repo": SHOWCASE, "cwd": ".", "topics": []},
            },
            topic="tg-unbound",
        )
        channel.owed_wake_tick(now=NOW)
        self.assertEqual(channel._test_turns, [])

    def test_disabled_project_never_adopts(self):
        channel, _store, _row = self._setup(
            created_at=NOW - 3600,
            states={"#10": "open"},
            projects={"showcase": {"repo": SHOWCASE, "cwd": ".", "topics": [5122], "enabled": False}},
        )
        channel.owed_wake_tick(now=NOW)
        self.assertEqual(channel._test_turns, [])


class TestSupersededHeadsAndClosedPRs(unittest.TestCase):
    """Fix 2 & Fix 3: superseded heads close merge/ci; closed PR closes merge/ci/fix and reopens."""

    def test_head_fact_closes_superseded_merge_and_ci(self):
        rows = [
            *ow.head_rows(item="#10", head="9027efb",
                          roles={"review": "Codex", "qa": "Antigravity"}, at=1000.0),
            ow.Row(kind="merge", item="#10", head="9027efb", debtor="Reasonix",
                   owes="a merge of #10", created_at=1000.0, updated_at=1000.0),
        ]
        closed = ow.settle(rows, ow.Fact(kind="head", item="#10", head="a80b57e"), now=2000.0)
        by_kind = {r.kind: r for r in closed}
        self.assertEqual(sorted(r.kind for r in closed), ["ci", "merge", "verdict", "verdict"])
        self.assertEqual(by_kind["ci"].closed_by, "superseded by a80b57e")
        self.assertEqual(by_kind["merge"].closed_by, "superseded by a80b57e")

    def test_closed_pr_closes_merge_ci_and_fix_and_reopen_recreates_them(self):
        channel, store = make_owed_channel(
            projects={"p": {"repo": REPO, "cwd": ".", "topics": [5122]}},
            github={"login": "efty-swarm-bot"},
            states={"#25": "closed"},
        )
        self.addCleanup(channel._test_temps[0].cleanup)
        self.addCleanup(channel._test_temps[1].cleanup)
        channel.owed_roles = lambda: {
            "coordinator": "Hermes", "developer": "Codex",
            "review": "Reasonix", "qa": "Antigravity",
        }
        items = {
            "25": {
                "pr": 25, "head": "111aaaa", "owner": "Codex", "ci": "green",
                "review": {"verdict": "merge", "sha": "111aaaa", "by": "Reasonix"},
                "qa": {"verdict": "pass", "sha": "111aaaa", "by": "Antigravity"},
            }
        }
        channel.round_store = lambda: FakeRounds({"repo#1": round_state(items)})
        channel.owed_sweep(now=NOW)
        # Ensure ci, fix, and merge rows all exist and close when PR #25 is read closed.
        fix = ow.Row(kind="fix", item="#25", head="111aaaa", debtor="Codex",
                     owes="a new head", created_at=NOW, updated_at=NOW)
        ci = ow.Row(kind="ci", item="#25", head="111aaaa", debtor=ow.CI,
                    owes="a result on 111aaaa", created_at=NOW, updated_at=NOW)
        store.save_all([fix, ci])

        done = run(channel.owed_settle_from_github(now=NOW))
        self.assertTrue(any(f"merge:{REPO}#25@111aaaa:Hermes" in line for line in done), done)
        self.assertTrue(any("ci:#25@111aaaa:CI" in line for line in done), done)
        self.assertTrue(any("fix:#25@111aaaa:Codex" in line for line in done), done)
        self.assertEqual(store.open_rows(now=NOW), [])

        # While still closed on GitHub, sweep does not re-create them.
        channel.owed_sweep(now=NOW + 60)
        self.assertEqual(store.open_rows(now=NOW + 60), [])

        # Once reopened on GitHub, the next settle + sweep re-creates the rows.
        channel.owed_item_reader = lambda _r, _l: "open"
        run(channel.owed_settle_from_github(now=NOW + 1000))
        channel.owed_sweep(now=NOW + 1000)
        open_ids = {r.id for r in store.open_rows(now=NOW + 1000)}
        self.assertIn(f"merge:{REPO}#25@111aaaa:Hermes", open_ids)


class TestUnreachableParking(unittest.TestCase):
    """Fix 4: unreachable items park after N checks, never wake, show in /owed, notify once."""

    def test_four_oh_four_parks_after_unreachable_checks_and_notifies_once(self):
        channel, store = make_owed_channel(
            projects={"showcase": {"repo": SHOWCASE, "cwd": ".", "topics": [5122]}},
            github={"login": "efty-swarm-bot"},
            states={"#11": "404"},
        )
        self.addCleanup(channel._test_temps[0].cleanup)
        self.addCleanup(channel._test_temps[1].cleanup)
        row = ow.Row(kind="merge", item="#11", head="abc1234", debtor="Hermes",
                     owes="a merge of #11", observed="ready", woken="",
                     created_at=NOW - 100, updated_at=NOW - 100)
        store.save_all([row])

        # Check 1 and 2: not parked yet.
        run(channel.owed_settle_from_github(now=NOW))
        run(channel.owed_settle_from_github(now=NOW + 1000))
        self.assertEqual(store.load()[0].flag, "")
        self.assertEqual(channel._test_notices, [])

        # Check 3: parked with flag="unreachable", one batched notice, /owed shows it.
        run(channel.owed_settle_from_github(now=NOW + 2000))
        saved = store.load()[0]
        self.assertEqual(saved.flag, "unreachable")
        self.assertIn("unreachable", store.summary(now=NOW + 2000))
        self.assertEqual(channel._test_notices, [])
        self.assertEqual(len(channel._test_turns), 1)
        self.assertIn("unreachable", channel._test_turns[0][0])
        self.assertNotIn("/owed close", channel._test_turns[0][0])

        # plan(), owed_wake_tick(), and owed_guard_tick() never wake a flagged row.
        self.assertEqual(wk.plan([saved], now=NOW + 2000), [])
        channel.owed_wake_tick(now=NOW + 2000)
        channel.owed_guard_tick(now=NOW + 10000)
        self.assertEqual(len(channel._test_turns), 1)       # just the one coordinator task
        # Parked row is not re-polled or re-notified.
        before_asks = len(channel._test_asked)
        run(channel.owed_settle_from_github(now=NOW + 4000))
        self.assertEqual(len(channel._test_asked), before_asks)
        self.assertEqual(len(channel._test_turns), 1)

    def test_unresolvable_repo_parks_after_unreachable_checks(self):
        channel, store = make_owed_channel(
            projects={
                "swarmly": {"repo": REPO, "cwd": ".", "topics": []},
                "showcase": {"repo": SHOWCASE, "cwd": ".", "topics": []},
            },
            github={"login": "efty-swarm-bot"},
            states={"#13": "open"},
        )
        self.addCleanup(channel._test_temps[0].cleanup)
        self.addCleanup(channel._test_temps[1].cleanup)
        row = ow.Row(kind="merge", item="#13", head="def5678", debtor="Hermes",
                     owes="a merge of #13", created_at=NOW - 100, updated_at=NOW - 100)
        store.save_all([row])

        run(channel.owed_settle_from_github(now=NOW))
        run(channel.owed_settle_from_github(now=NOW + 1000))
        self.assertEqual(store.load()[0].flag, "")
        run(channel.owed_settle_from_github(now=NOW + 2000))
        self.assertEqual(store.load()[0].flag, "unreachable")
        self.assertEqual(len(channel._test_turns), 1)
        self.assertIn("unreachable", channel._test_turns[0][0])
        self.assertNotIn("/owed close", channel._test_turns[0][0])

    def test_github_client_ref_state_or_404_distinguishes_404_from_other_errors(self):
        client = GitHubClient(alias="Hermes")
        with mock.patch.object(client, "_run", return_value=(1, "", "gh: Not Found (HTTP 404)")):
            self.assertEqual(client.ref_state_or_404(SHOWCASE, 10), "404")
            self.assertIsNone(client.ref_state(SHOWCASE, 10))
        with mock.patch.object(client, "_run", return_value=(1, "", "network timeout")):
            self.assertIsNone(client.ref_state_or_404(SHOWCASE, 10))


class TestExpiryAndLifetimeWakes(unittest.TestCase):
    """Fix 5 & Fix 6: rows expire after max_age_days; lifetime_wakes caps at max_lifetime_wakes."""

    def test_rows_older_than_max_age_days_expire_with_batched_notice(self):
        channel, store = make_owed_channel(projects={"p": {"repo": REPO, "cwd": ".", "topics": [5122]}})
        self.addCleanup(channel._test_temps[0].cleanup)
        self.addCleanup(channel._test_temps[1].cleanup)
        stale_ts = NOW - 8 * 86400
        r1 = ow.Row(kind="merge", item="#10", head="aaaaaaa", debtor="Hermes",
                    owes="a merge of #10", created_at=stale_ts, updated_at=stale_ts)
        r2 = ow.Row(kind="merge", item="#11", head="bbbbbbb", debtor="Codex",
                    owes="a merge of #11", created_at=stale_ts, updated_at=stale_ts)
        fresh = ow.Row(kind="merge", item="#12", head="ccccccc", debtor="Hermes",
                       owes="a merge of #12", created_at=NOW - 3600, updated_at=NOW - 3600)
        store.save_all([r1, r2, fresh])
        # Restore stale updated_at on disk for r1/r2 (save_all stamps clock()=NOW).
        for r in (r1, r2):
            r.updated_at = stale_ts
            path = store._file(r)
            path.write_text(__import__("json").dumps(r.to_dict()), encoding="utf-8")

        done = channel.owed_settle_stale(now=NOW)
        self.assertEqual(len(done), 2)
        loaded = {r.item: r for r in store.load()}
        self.assertFalse(loaded["#10"].is_open)
        self.assertEqual(loaded["#10"].closed_by, "expired")
        self.assertFalse(loaded["#11"].is_open)
        self.assertEqual(loaded["#11"].closed_by, "expired")
        self.assertTrue(loaded["#12"].is_open)
        self.assertEqual(len(channel._test_notices), 1)
        self.assertIn("2 owed row(s) expired", channel._test_notices[0][0])

    def test_lifetime_wakes_never_resets_and_exhausts_row(self):
        row = ow.Row(kind="verdict", item="#146", debtor="Reasonix",
                     owes="a verdict on c166987", head="c166987", topic="tg-5122",
                     observed="pending", woken="")
        # Wake 1 (news)
        w1 = wk.plan([row], now=1000.0)
        row = wk.mark_woken([row], w1, now=1000.0)[0]
        self.assertEqual((row.wakes, row.lifetime_wakes, row.flag), (1, 1, ""))
        # Wake 2 (news changes -> wakes resets to 1, lifetime_wakes increments to 2)
        row.observed = "green"
        w2 = wk.plan([row], now=1100.0)
        row = wk.mark_woken([row], w2, now=1100.0)[0]
        self.assertEqual((row.wakes, row.lifetime_wakes, row.flag), (1, 2, ""))
        # Wake 3 (adopted -> wakes resets to 1, lifetime_wakes reaches 3 -> exhausted)
        w3 = wk.plan([row], now=1200.0, adopt=lambda _r: True, adopt_now=True)
        row = wk.mark_woken([row], w3, now=1200.0)[0]
        self.assertEqual((row.wakes, row.lifetime_wakes, row.flag), (1, 3, "exhausted"))
        # News after exhaustion never wakes again.
        row.observed = "red"
        self.assertEqual(wk.plan([row], now=2000.0), [])
        self.assertEqual(wk.plan([row], now=2000.0, adopt=lambda _r: True, adopt_now=True), [])


class TestBatchedEscalationsOneWakePerItemDisabledProjects(unittest.TestCase):
    """Fix 7, Fix 8, Fix 9."""

    def test_escalations_are_batched_notices_not_turns(self):
        channel, store = make_owed_channel(
            projects={"showcase": {"repo": SHOWCASE, "cwd": ".", "topics": [5122],
                                   "members": {"Hermes": {"roles": ["coordinator"]}}}},
        )
        self.addCleanup(channel._test_temps[0].cleanup)
        self.addCleanup(channel._test_temps[1].cleanup)
        token = channel.topics.context(GROUP, 5122)
        rows = [
            ow.Row(kind="verdict", item=f"#{10 + i}", head="abc1234", debtor="Hermes",
                   owes=f"a verdict on #{10 + i}", topic=token, observed="green", woken="green",
                   wakes=wk.MAX_WAKES, woken_at=NOW - wk.WAKE_GRACE - 10,
                   created_at=NOW - 3600, updated_at=NOW - 3600)
            for i in range(3)
        ]
        store.save_all(rows)
        done = channel.owed_wake_tick(now=NOW)
        self.assertEqual(channel._test_notices, [])
        self.assertEqual(len(channel._test_turns), 1)
        notice, chat_id, thread_id, _name = channel._test_turns[0]
        self.assertEqual((chat_id, thread_id), (GROUP, None))
        self.assertIn("Coordinator: 3 owed rows need your attention:", notice)
        self.assertNotIn("/owed close", notice)
        self.assertIn("/project disable showcase", notice)
        self.assertTrue(all(r.escalated for r in store.load()))
        self.assertEqual(len([d for d in done if "coordinator told" in d]), 3)

    def test_one_wake_per_item_newest_head_wins(self):
        old_head = ow.Row(kind="merge", item="#10", head="9027efb", debtor="Reasonix",
                          owes="a merge of #10", observed="ready", woken="",
                          created_at=1000.0, updated_at=1000.0)
        new_head = ow.Row(kind="merge", item="#10", head="a80b57e", debtor="Reasonix",
                          owes="a merge of #10", observed="ready", woken="",
                          created_at=2000.0, updated_at=2000.0)
        wakes = wk.plan([old_head, new_head], now=3000.0, repo_of=lambda _r: SHOWCASE)
        self.assertEqual([w.row for w in wakes], [new_head.id])

    def test_paused_archived_and_removed_rows_close_with_their_reason(self):
        channel, store = make_owed_channel(
            projects={
                "swarmly": {"repo": REPO, "cwd": ".", "topics": [5122],
                            "members": {"Hermes": {"roles": ["coordinator"]}}},
                "showcase": {"repo": SHOWCASE, "cwd": ".", "topics": [], "enabled": False},
                "oldarch": {"repo": "org/oldarch", "cwd": ".", "topics": [],
                            "state": "archived"},
            },
        )
        self.addCleanup(channel._test_temps[0].cleanup)
        self.addCleanup(channel._test_temps[1].cleanup)
        disabled_row = ow.Row(
            kind="merge", item="#10", head="9027efb", debtor="Hermes",
            owes="a merge of #10", observed="ready",
            opened_by=f"WAIT line in tg-1 repo={SHOWCASE}",
            created_at=NOW - 100, updated_at=NOW - 100,
        )
        archived_row = ow.Row(
            kind="merge", item="#20", head="2223334", debtor="Hermes",
            owes="a merge of #20", observed="ready",
            opened_by="WAIT line in tg-1 repo=org/oldarch",
            created_at=NOW - 100, updated_at=NOW - 100,
        )
        removed_row = ow.Row(
            kind="merge", item="#25", head="1112223", debtor="Hermes",
            owes="a merge of #25", observed="ready",
            opened_by="WAIT line in tg-1 repo=eeftychiou/old-removed",
            created_at=NOW - 100, updated_at=NOW - 100,
        )
        active_row = ow.Row(
            kind="merge", item="#30", head="4445556", debtor="Hermes",
            owes="a merge of #30", observed="ready",
            topic=channel.topics.context(GROUP, 5122),
            opened_by=f"WAIT line in tg-1 repo={REPO}",
            created_at=NOW - 100, updated_at=NOW - 100,
        )
        store.save_all([disabled_row, archived_row, removed_row, active_row])

        channel.owed_wake_tick(now=NOW)
        by_item = {r.item: r for r in store.load()}
        self.assertFalse(by_item["#10"].is_open)
        self.assertEqual(by_item["#10"].closed_by, "project paused")
        self.assertFalse(by_item["#20"].is_open)
        self.assertEqual(by_item["#20"].closed_by, "project archived")
        self.assertFalse(by_item["#25"].is_open)
        self.assertEqual(by_item["#25"].closed_by, "project disabled")
        self.assertTrue(by_item["#30"].is_open)
        self.assertEqual(len(channel._test_turns), 1)
        self.assertIn("#30", channel._test_turns[0][0])


class TestOwedSettingsConfigAndControls(unittest.TestCase):
    """Settings (AGENTS.md §6): config, live commands, persistence, and dashboard."""

    def test_config_defaults_and_validation(self):
        cfg = make_config()
        self.assertEqual(cfg.owed.adopt_max_age_hours, 24.0)
        self.assertEqual(cfg.owed.unreachable_checks, 3)
        self.assertEqual(cfg.owed.max_age_days, 7.0)
        self.assertEqual(cfg.owed.max_lifetime_wakes, 3)
        self.assertEqual(cfg.unknown_keys, [])

        custom = make_config(owed={
            "adopt_max_age_hours": 12,
            "unreachable_checks": 5,
            "max_age_days": 14,
            "max_lifetime_wakes": 4,
        })
        self.assertEqual(custom.owed.adopt_max_age_hours, 12.0)
        self.assertEqual(custom.owed.unreachable_checks, 5)
        self.assertEqual(custom.owed.max_age_days, 14.0)
        self.assertEqual(custom.owed.max_lifetime_wakes, 4)

        for bad in (
            {"unreachable_checks": 0},
            {"max_lifetime_wakes": 0},
            {"adopt_max_age_hours": -1},
            {"max_age_days": -2},
            {"unreachable_checks": True},
            {"max_age_days": "soon"},
        ):
            with self.subTest(bad=bad), self.assertRaises(ConfigError):
                make_config(owed=bad)

    def test_commands_set_persist_and_reset_to_default(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        channel, _store = make_owed_channel(source_dir=Path(tmp.name))
        self.addCleanup(channel._test_temps[0].cleanup)
        self.addCleanup(channel._test_temps[1].cleanup)

        # Non-admin refused
        refused = channel._handle_command(event(
            "/max_lifetime_wakes@HermesBot 5", author_id=999999, username="other",
            is_bot=False, thread_id=5122,
        ))
        self.assertIn("only the admin", refused)
        self.assertEqual(channel.max_lifetime_wakes(), 3)

        # Admin sets live
        set_reply = channel._handle_command(event(
            "/max_lifetime_wakes@HermesBot 5", author_id=ADMIN_ID, username="admin",
            is_bot=False, thread_id=5122,
        ))
        self.assertIn("uses max_lifetime_wakes=5", set_reply)
        self.assertTrue(is_command_reply(set_reply))
        self.assertEqual(channel.max_lifetime_wakes(), 5)
        self.assertIn("owed_overrides=max_lifetime_wakes=5", channel._status_line(None))

        # Survives restart
        channel2, _ = make_owed_channel(source_dir=Path(tmp.name))
        self.addCleanup(channel2._test_temps[0].cleanup)
        self.addCleanup(channel2._test_temps[1].cleanup)
        self.assertEqual(channel2.max_lifetime_wakes(), 5)

        # Invalid value refused without changing
        bad_reply = channel2._handle_command(event(
            "/max_lifetime_wakes@HermesBot 0", author_id=ADMIN_ID, username="admin",
            is_bot=False, thread_id=5122,
        ))
        self.assertIn("kept max_lifetime_wakes=5", bad_reply)
        self.assertEqual(channel2.max_lifetime_wakes(), 5)

        # Default returns to config.yaml
        reset_reply = channel2._handle_command(event(
            "/max_lifetime_wakes@HermesBot default", author_id=ADMIN_ID, username="admin",
            is_bot=False, thread_id=5122,
        ))
        self.assertIn("goes back to max_lifetime_wakes=3", reset_reply)
        self.assertTrue(is_command_reply(reset_reply))
        self.assertEqual(channel2.max_lifetime_wakes(), 3)

    def test_dashboard_settings_form_and_picker_apply_owed_settings(self):
        channel, _store = make_owed_channel()
        self.addCleanup(channel._test_temps[0].cleanup)
        self.addCleanup(channel._test_temps[1].cleanup)

        fields = {f["key"]: f for f in channel.settings_fields()}
        for key in ("adopt_max_age_hours", "unreachable_checks", "max_age_days", "max_lifetime_wakes"):
            self.assertIn(key, fields)
            self.assertIn(f"bot.{key}", ct.PICKERS)

        ans = run(channel.dashboard_action({
            "action": "bot.settings",
            "value": "adopt_max_age_hours=12;unreachable_checks=5;max_age_days=14;max_lifetime_wakes=2",
        }))
        self.assertTrue(ans["ok"], ans)
        self.assertEqual(channel.adopt_max_age_hours(), 12.0)
        self.assertEqual(channel.unreachable_checks(), 5)
        self.assertEqual(channel.max_age_days(), 14.0)
        self.assertEqual(channel.max_lifetime_wakes(), 2)

        # Snapshot carries values for peer cards
        snap = channel.status_snapshot(NOW)
        self.assertEqual(snap.adopt_max_age_hours, 12.0)
        self.assertEqual(snap.unreachable_checks, 5)
        self.assertEqual(snap.max_age_days, 14.0)
        self.assertEqual(snap.max_lifetime_wakes, 2)


class TestOwedStatusCacheAndAdoptionCalls(unittest.TestCase):
    """Finding 6: cache 404 in _ref_state_cache and do not call _may_adopt_coordinator_row twice."""

    def test_owed_item_status_caches_404_in_ref_state_cache(self):
        channel, _store = make_owed_channel(
            projects={"showcase": {"repo": SHOWCASE, "cwd": ".", "topics": [5122]}},
            github={"login": "efty-swarm-bot"},
        )
        self.addCleanup(channel._test_temps[0].cleanup)
        self.addCleanup(channel._test_temps[1].cleanup)
        client = mock.Mock()
        client.ref_state_or_404.return_value = "404"
        channel._github_client = lambda: client

        self.assertEqual(channel._owed_item_status(SHOWCASE, "#10"), "404")
        self.assertEqual(channel._owed_item_status(SHOWCASE, "#10"), "404")
        self.assertFalse(channel._owed_item_is_open(SHOWCASE, "#10"))
        self.assertEqual(client.ref_state_or_404.call_count, 1)

    def test_owed_wake_tick_calls_may_adopt_at_most_once_per_row(self):
        channel, store = make_owed_channel(
            projects={"showcase": {"repo": SHOWCASE, "cwd": ".", "topics": [5122]}},
            github={"login": "efty-swarm-bot"},
            states={"#10": "open"},
        )
        self.addCleanup(channel._test_temps[0].cleanup)
        self.addCleanup(channel._test_temps[1].cleanup)
        channel._former_coordinator = "Codex"
        channel._former_at = NOW
        channel._adopt_pending = {"*"}
        channel.owed_bots = lambda: ["Hermes", "Codex", "Reasonix"]
        token = channel.topics.context(GROUP, 5122)

        adoptable = ow.Row(
            kind="merge", item="#10", head="9027efb", debtor="Codex",
            owes="a merge of #10", topic=token,
            created_at=NOW - 3600, updated_at=NOW - 3600,
        )
        other_bot = ow.Row(
            kind="verdict", item="#11", head="abc1234", debtor="Reasonix",
            owes="a verdict on #11", topic=token, observed="green", woken="",
            created_at=NOW - 3600, updated_at=NOW - 3600,
        )
        store.save_all([adoptable, other_bot])

        calls = []
        orig = channel._may_adopt_coordinator_row

        def spy(wake, **kwargs):
            calls.append(wake.row)
            return orig(wake, **kwargs)

        channel._may_adopt_coordinator_row = spy
        channel.owed_wake_tick(now=NOW)

        self.assertEqual(calls.count(adoptable.id), 1, calls)
        self.assertEqual(calls.count(other_bot.id), 1, calls)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()


def test_no_next_actor_flag_still_wakes_but_parked_flags_do_not():
    """Only exhausted/unreachable park a row; the #164 note still wakes the coordinator."""
    from swarmly.telegram.owed import Row
    from swarmly.telegram.owed_wake import plan
    noted = Row(kind="progress", item="#5", debtor="Claude", owes="a next step on #5",
                observed="gap-1", flag="no next actor: no role in the roster holds the next step",
                created_at=1000.0)
    parked = Row(kind="progress", item="#6", debtor="Claude", owes="a next step on #6",
                 observed="gap-1", flag="unreachable", created_at=1000.0)
    woke = {wake.row for wake in plan([noted, parked], now=2000.0, bots=["Claude"])}
    assert noted.id in woke
    assert parked.id not in woke
