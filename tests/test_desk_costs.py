"""Plan-fee allocation and plan use (dashboard v2 §7.1/§7.3, slice 6.7 / #702).

A plan account pays a fixed monthly fee, allocated to projects by each project's share of
that account's tokens in the month. Spend sums only metered accounts' ``spend`` rows;
plan turns are API-equivalent, never Spend. The first month of ledger history and any month
with rows predating the ledger v2 fields is marked partial. Quota reported by a runtime is
shown per plan account where reported.
"""

from __future__ import annotations

import datetime
import importlib
import unittest

from swarmly.telegram import usage as us


def costs_module():
    try:
        return importlib.import_module("swarmly.telegram.desk.costs")
    except ModuleNotFoundError as exc:       # parent commit: the slice does not exist yet
        raise AssertionError("swarmly.telegram.desk.costs is missing") from exc


def ts(year, month, day, hour=12, minute=0):
    return datetime.datetime(year, month, day, hour, minute,
                             tzinfo=datetime.timezone.utc).timestamp()


def book():
    from swarmly.telegram import prices as prices_mod
    return prices_mod.PriceBook((
        prices_mod.Account(id="claude-max", billing="plan", bots=("Claudebot",),
                           fee_usd_month=200.0),
        prices_mod.Account(id="chatgpt-pro", billing="plan", bots=("Codex",),
                           fee_usd_month=200.0),
        prices_mod.Account(id="google-ultra", billing="plan",
                           bots=("Antigravity", "Hydrogen"), fee_usd_month=250.0),
        prices_mod.Account(id="deepseek-api", billing="metered",
                           bots=("DeepSeek", "Reasonix")),
    ), ())


def entry(alias, started, *, project="app", account="", adapter="claude",
          tokens_in=0, tokens_out=0, cost_kind="api_equivalent",
          cost_est_usd=None, cost_usd=None, quota_left=None, quota_resets_at=None):
    return us.Entry(
        alias=alias, started=started, ended=started + 1, topic="tg-1", model="m",
        project=project, role="developer", adapter=adapter, account=account,
        tokens_in=tokens_in, tokens_out=tokens_out, cost_kind=cost_kind,
        cost_est_usd=cost_est_usd, cost_usd=cost_usd,
        quota_left=quota_left, quota_resets_at=quota_resets_at,
        turn_id=f"turn-{alias}-{started}")


class AllocationTests(unittest.TestCase):
    def setUp(self):
        self.costs = costs_module()
        self.book = book()

    def test_a_plan_fee_splits_across_projects_by_token_share(self):
        rows = [
            entry("Claudebot", ts(2026, 12, 10), project="app", account="claude-max",
                  tokens_in=50_000, tokens_out=20_000, cost_est_usd=0.6),
            entry("Claudebot", ts(2026, 12, 11), project="web", account="claude-max",
                  tokens_in=20_000, tokens_out=10_000, cost_est_usd=0.4),
        ]
        report = self.costs.month_costs(rows, self.book, "2026-12")
        self.assertEqual(report["month"], "2026-12")
        self.assertAlmostEqual(report["totals"]["plan_fees_usd"], 200.0, places=6)
        self.assertAlmostEqual(report["by_project"]["app"]["plan_fees_usd"], 140.0,
                               places=6)
        self.assertAlmostEqual(report["by_project"]["web"]["plan_fees_usd"], 60.0,
                               places=6)
        account = report["accounts"]["claude-max"]
        self.assertEqual(account["billing"], "plan")
        self.assertAlmostEqual(account["fee_usd_month"], 200.0, places=6)
        self.assertAlmostEqual(account["allocated_usd"], 200.0, places=6)
        self.assertAlmostEqual(account["allocated_by_project"]["app"], 140.0, places=6)
        self.assertAlmostEqual(account["allocated_by_project"]["web"], 60.0, places=6)
        self.assertEqual(account["tokens_by_project"], {"app": 70_000, "web": 30_000})
        self.assertAlmostEqual(account["unallocated_usd"], 0.0, places=6)
        # chatgpt-pro (200) and google-ultra (250) are idle this month
        self.assertAlmostEqual(report["totals"]["unallocated_usd"], 450.0, places=6)

    def test_allocation_is_recomputed_live_as_the_month_grows(self):
        rows = [
            entry("Claudebot", ts(2026, 12, 10), project="app", account="claude-max",
                  tokens_in=50_000, tokens_out=20_000),
            entry("Claudebot", ts(2026, 12, 11), project="web", account="claude-max",
                  tokens_in=20_000, tokens_out=10_000),
        ]
        first = self.costs.month_costs(rows, self.book, "2026-12")
        self.assertAlmostEqual(first["by_project"]["app"]["plan_fees_usd"], 140.0,
                               places=6)
        rows.append(entry("Claudebot", ts(2026, 12, 12), project="web",
                          account="claude-max", tokens_in=40_000))
        second = self.costs.month_costs(rows, self.book, "2026-12")
        self.assertAlmostEqual(second["by_project"]["app"]["plan_fees_usd"], 100.0,
                               places=6)
        self.assertAlmostEqual(second["by_project"]["web"]["plan_fees_usd"], 100.0,
                               places=6)

    def test_general_is_the_empty_project_bucket_and_gets_its_token_share(self):
        rows = [
            entry("Claudebot", ts(2026, 12, 10), project="app", account="claude-max",
                  tokens_in=30_000, tokens_out=0, cost_est_usd=0.1),
            entry("Claudebot", ts(2026, 12, 10), project="", account="claude-max",
                  tokens_in=70_000, tokens_out=0, cost_est_usd=0.2),
        ]
        report = self.costs.month_costs(rows, self.book, "2026-12")
        self.assertAlmostEqual(report["by_project"]["app"]["plan_fees_usd"], 60.0,
                               places=6)
        self.assertAlmostEqual(report["by_project"][""]["plan_fees_usd"], 140.0,
                               places=6)
        self.assertAlmostEqual(report["totals"]["plan_fees_usd"], 200.0, places=6)

    def test_an_unused_plan_account_allocates_nothing_but_reports_its_fee_unallocated(self):
        report = self.costs.month_costs([], self.book, "2026-12")
        self.assertAlmostEqual(report["totals"]["plan_fees_usd"], 0.0, places=6)
        self.assertAlmostEqual(report["totals"]["unallocated_usd"], 650.0, places=6)
        self.assertAlmostEqual(report["accounts"]["claude-max"]["allocated_usd"], 0.0,
                               places=6)
        self.assertAlmostEqual(report["accounts"]["claude-max"]["unallocated_usd"], 200.0,
                               places=6)
        self.assertAlmostEqual(report["accounts"]["chatgpt-pro"]["unallocated_usd"], 200.0,
                               places=6)
        self.assertAlmostEqual(report["accounts"]["google-ultra"]["unallocated_usd"],
                               250.0, places=6)
        self.assertEqual(report["accounts"]["claude-max"]["allocated_by_project"], {})


class ThreeTotalsTests(unittest.TestCase):
    def setUp(self):
        self.costs = costs_module()
        self.book = book()

    def test_spend_plan_fees_and_api_equivalent_stay_separate(self):
        rows = [
            entry("DeepSeek", ts(2026, 12, 10), project="app", account="deepseek-api",
                  adapter="dsh", tokens_in=1000, tokens_out=500,
                  cost_kind="spend", cost_est_usd=1.5, cost_usd=0.9),
            # a metered row without a cost_kind is not Spend
            entry("DeepSeek", ts(2026, 12, 10), project="app", account="deepseek-api",
                  adapter="dsh", tokens_in=1000, tokens_out=500,
                  cost_kind=None, cost_est_usd=2.0),
            # no price estimate: the reported cost is the fallback
            entry("DeepSeek", ts(2026, 12, 11), project="web", account="deepseek-api",
                  adapter="dsh", tokens_in=1000, tokens_out=500,
                  cost_kind="spend", cost_est_usd=None, cost_usd=0.25),
            entry("Claudebot", ts(2026, 12, 10), project="app", account="claude-max",
                  adapter="claude", tokens_in=1000, tokens_out=500,
                  cost_kind="api_equivalent", cost_est_usd=0.4, cost_usd=0.3),
        ]
        report = self.costs.month_costs(rows, self.book, "2026-12")
        self.assertAlmostEqual(report["totals"]["spend_usd"], 1.75, places=6)
        self.assertAlmostEqual(report["totals"]["plan_fees_usd"], 200.0, places=6)
        self.assertAlmostEqual(report["totals"]["api_equivalent_usd"], 0.4, places=6)
        self.assertAlmostEqual(report["totals"]["unallocated_usd"], 450.0, places=6)
        self.assertAlmostEqual(report["by_project"]["app"]["spend_usd"], 1.5, places=6)
        self.assertAlmostEqual(report["by_project"]["web"]["spend_usd"], 0.25, places=6)
        self.assertAlmostEqual(report["by_project"]["app"]["api_equivalent_usd"], 0.4,
                               places=6)
        # by project x bot
        self.assertAlmostEqual(
            report["by_project"]["app"]["bots"]["DeepSeek"]["spend_usd"], 1.5, places=6)
        self.assertAlmostEqual(
            report["by_project"]["app"]["bots"]["Claudebot"]["api_equivalent_usd"], 0.4,
            places=6)

    def test_a_plan_account_row_never_lands_in_spend(self):
        rows = [
            # even a row that claims "spend" on a plan account is API-equivalent, not Spend
            entry("Claudebot", ts(2026, 12, 10), project="app", account="claude-max",
                  adapter="claude", tokens_in=1000, tokens_out=500,
                  cost_kind="spend", cost_est_usd=9.0, cost_usd=8.0),
        ]
        report = self.costs.month_costs(rows, self.book, "2026-12")
        self.assertAlmostEqual(report["totals"]["spend_usd"], 0.0, places=6)
        self.assertAlmostEqual(report["totals"]["api_equivalent_usd"], 9.0, places=6)
        self.assertAlmostEqual(report["by_project"]["app"]["spend_usd"], 0.0, places=6)


    def test_unknown_or_unassigned_accounts_never_become_spend(self):
        rows = [
            entry("Claudebot", ts(2026, 12, 10), project="app", account="gone-account",
                  tokens_in=100, tokens_out=50, cost_kind="spend", cost_est_usd=5.0),
            entry("Hermes", ts(2026, 12, 10), project="web", account="",
                  tokens_in=40, tokens_out=10, cost_kind="spend", cost_est_usd=7.0),
        ]
        report = self.costs.month_costs(rows, self.book, "2026-12")
        self.assertAlmostEqual(report["totals"]["spend_usd"], 0.0, places=6)
        self.assertAlmostEqual(report["by_project"]["app"]["spend_usd"], 0.0, places=6)
        self.assertEqual(report["accounts"]["gone-account"]["tokens"], 150)
        self.assertIsNone(report["accounts"]["gone-account"]["billing"])
        self.assertEqual(report["by_project"]["web"]["tokens"], 50)

    def test_rows_without_any_cost_value_are_left_out_not_counted_as_zero(self):
        rows = [
            entry("DeepSeek", ts(2026, 12, 10), project="app", account="deepseek-api",
                  adapter="dsh", tokens_in=100, tokens_out=50, cost_kind="spend",
                  cost_est_usd=None, cost_usd=None),
            entry("Claudebot", ts(2026, 12, 10), project="app", account="claude-max",
                  adapter="claude", tokens_in=100, tokens_out=50,
                  cost_est_usd=None, cost_usd=None),
        ]
        report = self.costs.month_costs(rows, self.book, "2026-12")
        self.assertAlmostEqual(report["totals"]["spend_usd"], 0.0, places=6)
        self.assertAlmostEqual(report["totals"]["api_equivalent_usd"], 0.0, places=6)
        # allocation is by tokens, so the plan fee still allocates to the project
        self.assertAlmostEqual(report["totals"]["plan_fees_usd"], 200.0, places=6)


    def test_a_v2_row_with_empty_account_is_not_rebilled_through_todays_book(self):
        rows = [entry("Claudebot", ts(2026, 12, 10), project="app", account="",
                      cost_kind="spend", cost_est_usd=1.0, tokens_in=100, tokens_out=0)]
        report = self.costs.month_costs(rows, self.book, "2026-12")
        self.assertAlmostEqual(report["totals"]["spend_usd"], 0.0, places=6)
        self.assertAlmostEqual(report["accounts"]["claude-max"]["tokens"], 0.0, places=6)
        self.assertAlmostEqual(report["totals"]["plan_fees_usd"], 0.0, places=6)
        self.assertEqual(report["by_project"]["app"]["tokens"], 100)

    def test_a_dollar_account_fallback_does_not_apply_to_v2_rows(self):
        # marked as a v2 row by its adapter, but its account is missing: no account.
        row = {"alias": "Claudebot", "started": ts(2026, 12, 10), "project": "app",
               "adapter": "claude", "account": "", "cost_kind": "spend",
               "tokens_in": 100, "tokens_out": 0, "cost_est_usd": 1.0}
        report = self.costs.month_costs([row], self.book, "2026-12")
        self.assertAlmostEqual(report["totals"]["spend_usd"], 0.0, places=6)
        self.assertAlmostEqual(report["totals"]["plan_fees_usd"], 0.0, places=6)


class PartialMonthTests(unittest.TestCase):
    def setUp(self):
        self.costs = costs_module()
        self.book = book()

    def test_the_first_month_of_ledger_history_is_marked_partial(self):
        rows = [
            entry("Claudebot", ts(2026, 11, 10), account="claude-max",
                  tokens_in=1000, tokens_out=500, cost_est_usd=0.1),
            entry("Claudebot", ts(2026, 12, 10), account="claude-max",
                  tokens_in=1000, tokens_out=500, cost_est_usd=0.1),
        ]
        november = self.costs.month_costs(rows, self.book, "2026-11")
        december = self.costs.month_costs(rows, self.book, "2026-12")
        self.assertIs(november["partial"], True)
        self.assertIs(december["partial"], False)

    def test_a_month_with_pre_v2_rows_is_marked_partial(self):
        rows = [
            entry("Claudebot", ts(2026, 1, 10), account="claude-max",
                  tokens_in=1000, tokens_out=500, cost_est_usd=0.1),
            # a row written before the ledger v2 fields: no project/adapter/turn_id/cost kind
            us.Entry(alias="Claudebot", started=ts(2026, 2, 10), ended=ts(2026, 2, 10) + 1,
                     topic="tg-1", tokens_in=10, tokens_out=5, cost_usd=0.1),
        ]
        january = self.costs.month_costs(rows, self.book, "2026-01")
        february = self.costs.month_costs(rows, self.book, "2026-02")
        self.assertIs(january["partial"], True)          # first month anyway
        self.assertIs(february["partial"], True)         # pre-v2 row in this month
        # the legacy row is still attributed to its bot's account, in the "" bucket
        self.assertAlmostEqual(february["accounts"]["claude-max"]["allocated_usd"], 200.0,
                               places=6)
        self.assertAlmostEqual(february["by_project"][""]["plan_fees_usd"], 200.0,
                               places=6)

    def test_a_month_before_ledger_history_has_no_unallocated_plan_fees(self):
        """#724: there are no rows before history, not an idle plan paying its fee."""
        rows = [entry("Claudebot", ts(2026, 12, 10), account="claude-max",
                      tokens_in=1000, tokens_out=500, cost_est_usd=0.1)]
        for month in ("2020-01", "2026-11"):
            with self.subTest(month=month):
                report = self.costs.month_costs(rows, self.book, month)
                self.assertIs(report["partial"], False)
                self.assertAlmostEqual(report["totals"]["unallocated_usd"], 0.0, places=6)
                self.assertAlmostEqual(report["totals"]["plan_fees_usd"], 0.0, places=6)
                for account_id in ("claude-max", "chatgpt-pro", "google-ultra"):
                    self.assertAlmostEqual(
                        report["accounts"][account_id]["unallocated_usd"], 0.0, places=6)
        # Positive control: a month after history with no rows still shows idle plan fees.
        after = self.costs.month_costs(rows, self.book, "2027-01")
        self.assertAlmostEqual(after["totals"]["unallocated_usd"], 650.0, places=6)

    def test_a_month_with_no_rows_is_not_partial(self):
        rows = [entry("Claudebot", ts(2026, 12, 10), account="claude-max",
                      tokens_in=10, tokens_out=5)]
        report = self.costs.month_costs(rows, self.book, "2027-01")
        self.assertIs(report["partial"], False)
        self.assertAlmostEqual(report["totals"]["plan_fees_usd"], 0.0, places=6)


class PlanUseTests(unittest.TestCase):
    def setUp(self):
        self.costs = costs_module()
        self.book = book()

    def test_quota_is_shown_per_plan_account_where_reported(self):
        rows = [
            entry("Claudebot", ts(2026, 12, 10), account="claude-max",
                  quota_left=80.0, quota_resets_at=ts(2026, 12, 11)),
            entry("Claudebot", ts(2026, 12, 11), account="claude-max",
                  quota_left=40.0, quota_resets_at=ts(2026, 12, 12)),
            entry("Codex", ts(2026, 12, 10), account="chatgpt-pro"),     # no report
            entry("DeepSeek", ts(2026, 12, 10), account="deepseek-api",
                  adapter="dsh", cost_kind="spend", quota_left=5.0),    # metered: ignored
        ]
        report = self.costs.month_costs(rows, self.book, "2026-12")
        claude = report["plan_use"]["claude-max"]
        self.assertEqual(claude["quota_left"], 40.0)
        self.assertEqual(claude["quota_resets_at"], ts(2026, 12, 12))
        self.assertEqual(claude["reported_at"], ts(2026, 12, 11))
        self.assertEqual(claude["bot"], "Claudebot")
        self.assertEqual(claude["bots"]["Claudebot"]["quota_left"], 40.0)
        self.assertEqual(report["accounts"]["claude-max"]["plan_use"], claude)
        self.assertIsNone(report["plan_use"]["chatgpt-pro"])
        self.assertIsNone(report["accounts"]["chatgpt-pro"]["plan_use"])
        self.assertNotIn("deepseek-api", report["plan_use"])
        self.assertIsNone(report["accounts"]["deepseek-api"]["plan_use"])

    def test_each_bot_on_one_plan_keeps_its_latest_report_and_the_account_takes_the_newest(self):
        rows = [
            entry("Antigravity", ts(2026, 12, 10), account="google-ultra",
                  adapter="antigravity", quota_left=70.0, quota_resets_at=ts(2026, 12, 11)),
            entry("Hydrogen", ts(2026, 12, 11), account="google-ultra",
                  adapter="antigravity", quota_left=60.0, quota_resets_at=ts(2026, 12, 12)),
            entry("Antigravity", ts(2026, 12, 12), account="google-ultra",
                  adapter="antigravity", quota_resets_at=ts(2026, 12, 13)),  # resets only
        ]
        use = self.costs.plan_use(rows, self.book)
        account = use["google-ultra"]
        self.assertEqual(account["bot"], "Antigravity")       # newest report, even no left
        self.assertIsNone(account["quota_left"])
        self.assertEqual(account["quota_resets_at"], ts(2026, 12, 13))
        self.assertEqual(set(account["bots"]), {"Antigravity", "Hydrogen"})
        self.assertEqual(account["bots"]["Hydrogen"]["quota_left"], 60.0)
        self.assertEqual(account["bots"]["Antigravity"]["quota_resets_at"],
                         ts(2026, 12, 13))

    def test_no_reports_leave_every_plan_use_unknown(self):
        use = self.costs.plan_use([], self.book)
        self.assertEqual(set(use), {"claude-max", "chatgpt-pro", "google-ultra"})
        self.assertTrue(all(value is None for value in use.values()))

    def test_a_past_month_shows_its_own_quota_not_a_later_months_report(self):
        rows = [
            entry("Claudebot", ts(2026, 9, 10), account="claude-max", quota_left=99.0),
            entry("Claudebot", ts(2026, 11, 10), account="claude-max", quota_left=90.0),
            entry("Claudebot", ts(2026, 12, 10), account="claude-max", quota_left=5.0),
            entry("Claudebot", ts(2027, 1, 1, 0, 0), account="claude-max", quota_left=1.0),
        ]
        november = self.costs.month_costs(rows, self.book, "2026-11")
        december = self.costs.month_costs(rows, self.book, "2026-12")
        october = self.costs.month_costs(rows, self.book, "2026-10")
        self.assertEqual(november["plan_use"]["claude-max"]["quota_left"], 90.0)
        self.assertEqual(december["plan_use"]["claude-max"]["quota_left"], 5.0)
        self.assertEqual(october["plan_use"]["claude-max"]["quota_left"], 99.0)

    def test_a_quota_row_with_no_account_does_not_break_the_report(self):
        rows = [
            entry("Hermes", ts(2026, 12, 10), project="app", account="", quota_left=5.0),
            entry("Claudebot", ts(2026, 12, 10), project="app", account="gone-account",
                  quota_left=7.0),
        ]
        report = self.costs.month_costs(rows, self.book, "2026-12")
        self.assertTrue(all(value is None for value in report["plan_use"].values()))
        self.assertTrue(all(value["plan_use"] is None
                            for value in report["accounts"].values()
                            if value["billing"] == "plan"))

    def test_an_at_prefixed_alias_is_normalised(self):
        use = self.costs.plan_use([
            {"alias": "@Claudebot", "started": ts(2026, 12, 10),
             "account": "claude-max", "quota_left": 12.0},
        ], self.book)
        self.assertEqual(use["claude-max"]["bot"], "Claudebot")
        self.assertEqual(set(use["claude-max"]["bots"]), {"Claudebot"})


class EdgeTests(unittest.TestCase):
    def setUp(self):
        self.costs = costs_module()
        self.book = book()

    def test_row_tokens_falls_back_to_reported_split_kinds(self):
        row = us.Entry(alias="Claudebot", started=ts(2026, 12, 10), adapter="claude",
                       project="app", account="claude-max", tokens_fresh_in=100,
                       tokens_cache_read=20, tokens_cache_write=5)
        self.assertEqual(self.costs.row_tokens(row), 125)
        self.assertEqual(self.costs.row_tokens({"tokens_in": 10, "tokens_out": 7}), 17)
        self.assertEqual(self.costs.row_tokens(
            {"tokens_fresh_in": 100, "tokens_cache_read": 20,
             "tokens_cache_write": 5}), 125)
        self.assertEqual(self.costs.row_tokens({}), 0)

    def test_month_boundaries_are_utc_midnight_to_midnight(self):
        rows = [
            entry("Claudebot", ts(2026, 12, 1, 0, 0), account="claude-max",
                  tokens_in=10, tokens_out=0),
            entry("Claudebot", ts(2027, 1, 1, 0, 0), account="claude-max",
                  tokens_in=10, tokens_out=0),
        ]
        december = self.costs.month_costs(rows, self.book, "2026-12")
        january = self.costs.month_costs(rows, self.book, "2027-01")
        self.assertEqual(december["by_project"]["app"]["tokens"], 10)
        self.assertEqual(january["by_project"]["app"]["tokens"], 10)

    def test_each_v2_marker_alone_makes_a_month_not_legacy(self):
        first = entry("Claudebot", ts(2026, 12, 10), account="claude-max",
                      tokens_in=10, tokens_out=0)
        markers = (
            {"project": "app"}, {"role": "developer"}, {"adapter": "claude"},
            {"account": "claude-max"}, {"turn_id": "turn-1"},
            {"price_id": "dsh/x@2026-12-01"}, {"tokens_fresh_in": 0},
            {"tokens_cache_read": 0}, {"tokens_cache_write": 0},
            {"tokens_reasoning": 0}, {"cost_kind": "spend"}, {"cost_est_usd": 0.0},
            {"cost_est_approx": True},
        )
        for marker in markers:
            with self.subTest(marker=marker):
                row = {"alias": "Claudebot", "started": ts(2027, 1, 10), **marker}
                report = self.costs.month_costs([first, row], self.book, "2027-01")
                self.assertIs(report["partial"], False, marker)

    def test_zero_token_projects_get_no_allocation_and_zero_fee_allocates_nothing(self):
        rows = [
            entry("Claudebot", ts(2026, 12, 10), project="app", account="claude-max",
                  tokens_in=100, tokens_out=0),
            entry("Claudebot", ts(2026, 12, 10), project="empty", account="claude-max",
                  tokens_in=0, tokens_out=0),
        ]
        report = self.costs.month_costs(rows, self.book, "2026-12")
        self.assertAlmostEqual(report["by_project"]["app"]["plan_fees_usd"], 200.0,
                               places=6)
        self.assertAlmostEqual(report["by_project"]["empty"]["plan_fees_usd"], 0.0,
                               places=6)
        self.assertEqual(report["accounts"]["claude-max"]["allocated_by_project"],
                         {"app": 200.0})
        from swarmly.telegram import prices as prices_mod
        free_book = prices_mod.PriceBook((
            prices_mod.Account(id="free-plan", billing="plan", bots=("Claudebot",),
                               fee_usd_month=0.0),
        ), ())
        free = self.costs.month_costs(
            [entry("Claudebot", ts(2026, 12, 10), project="app", account="free-plan",
                   tokens_in=100, tokens_out=0)], free_book, "2026-12")
        self.assertAlmostEqual(free["totals"]["plan_fees_usd"], 0.0, places=6)
        self.assertAlmostEqual(free["totals"]["unallocated_usd"], 0.0, places=6)
        self.assertEqual(free["accounts"]["free-plan"]["allocated_by_project"], {})


class CalendarAndRowShapeTests(unittest.TestCase):
    def setUp(self):
        self.costs = costs_module()
        self.book = book()

    def test_month_key_and_bounds_are_utc(self):
        self.assertEqual(self.costs.utc_month(ts(2026, 12, 31, 23, 59)), "2026-12")
        self.assertEqual(self.costs.utc_month(ts(2027, 1, 1, 0, 0)), "2027-01")
        self.assertEqual(self.costs.month_bounds("2026-12"),
                         (ts(2026, 12, 1, 0, 0), ts(2027, 1, 1, 0, 0)))
        self.assertEqual(self.costs.month_bounds(ts(2026, 12, 15)),
                         (ts(2026, 12, 1, 0, 0), ts(2027, 1, 1, 0, 0)))
        for bad in ("2026-13", "2026-1", "not-a-month", float("nan"), True):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.costs.month_bounds(bad)

    def test_a_row_may_be_a_plain_mapping_instead_of_an_entry(self):
        rows = [{
            "alias": "Claudebot", "started": ts(2026, 12, 10), "project": "app",
            "adapter": "claude", "account": "claude-max", "tokens_in": 60_000,
            "tokens_out": 40_000, "cost_kind": "api_equivalent", "cost_est_usd": 0.5,
        }]
        report = self.costs.month_costs(rows, self.book, "2026-12")
        self.assertAlmostEqual(report["by_project"]["app"]["plan_fees_usd"], 200.0,
                               places=6)
        self.assertAlmostEqual(report["totals"]["api_equivalent_usd"], 0.5, places=6)


if __name__ == "__main__":      # pragma: no cover
    unittest.main()
